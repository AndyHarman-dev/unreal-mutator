#include "Containers/Ticker.h"
#include "Dom/JsonObject.h"
#include "Dom/JsonValue.h"
#include "Engine/Engine.h"
#include "HAL/FileManager.h"
#include "HAL/IConsoleManager.h"
#include "HAL/PlatformMisc.h"
#include "IAutomationControllerManager.h"
#include "IAutomationControllerModule.h"
#include "IAutomationReport.h"
#include "Misc/Char.h"
#include "Misc/CommandLine.h"
#include "Misc/FileHelper.h"
#include "Misc/Parse.h"
#include "Misc/Paths.h"
#include "Modules/ModuleManager.h"
#include "RenderingThread.h"
#include "Serialization/JsonSerializer.h"

DEFINE_LOG_CATEGORY_STATIC(LogUBMutatorRunner, Log, All);

namespace
{
struct FCounts
{
    int32 Passed = 0;
    int32 Failed = 0;
    int32 Incomplete = 0;
    TArray<TSharedPtr<FJsonValue>> Tests;
};

bool ParseId(const FString& Part, int32& Out)
{
    if (Part.IsEmpty() || Part.Len() > 10)
    {
        return false;
    }
    int64 Id = 0;
    for (TCHAR C : Part)
    {
        if (C < TEXT('0') || C > TEXT('9'))
        {
            return false;
        }
        Id = 10 * Id + (C - TEXT('0'));
    }
    if (Id > MAX_int32)
    {
        return false;
    }
    Out = static_cast<int32>(Id);
    return true;
}

bool ReadIds(const FString& Text, TArray<int32>& Out)
{
    TArray<FString> Parts;
    // -ExecCmds uses a comma to separate entire console commands.
    Text.ParseIntoArray(Parts, TEXT("+"), false);
    TSet<int32> Seen;
    for (const FString& Part : Parts)
    {
        int32 Id;
        if (!ParseId(Part, Id) || Seen.Contains(Id) || (Id == 0 && !Out.IsEmpty()))
        {
            return false;
        }
        Seen.Add(Id);
        Out.Add(Id);
    }
    return !Out.IsEmpty();
}

bool ValidFilter(const FString& Text)
{
    if (Text.IsEmpty())
    {
        return false;
    }
    for (TCHAR C : Text)
    {
        if (!FChar::IsAlnum(C) && C != TEXT('.') && C != TEXT('_') && C != TEXT('-'))
        {
            return false;
        }
    }
    return true;
}

FCounts CountTests(IAutomationControllerManager& Controller)
{
    FCounts Counts;
    if (Controller.GetNumDeviceClusters() != 1 || Controller.GetNumDevicesInCluster(0) != 1)
    {
        Counts.Incomplete = 1;
        return Counts;
    }
    for (const auto& Report : Controller.GetEnabledReports())
    {
        Counts.Tests.Add(MakeShared<FJsonValueString>(Report->GetFullTestPath()));
        switch (Report->GetState(0, 0))
        {
        case EAutomationState::Success: ++Counts.Passed; break;
        case EAutomationState::Fail: ++Counts.Failed; break;
        default: ++Counts.Incomplete; break;
        }
    }
    return Counts;
}
}

class FUBMutatorRunner final : public IModuleInterface
{
public:
    void StartupModule() override
    {
        Active = MakeUnique<TAutoConsoleVariable<int32>>(TEXT("ubmut.Active"), 0,
            TEXT("Active mutation schema ID (0 = baseline)"), ECVF_RenderThreadSafe);
        Command = MakeUnique<FAutoConsoleCommand>(TEXT("UBMut.Run"), TEXT("UBMut.Run <ids> <test-filter> <new-output.json>"),
            FConsoleCommandWithArgsDelegate::CreateRaw(this, &FUBMutatorRunner::Start));
    }

    void ShutdownModule() override
    {
        if (TickHandle.IsValid())
        {
            FTSTicker::RemoveTicker(TickHandle);
        }
        if (Controller && CompleteHandle.IsValid())
        {
            Controller->OnTestsComplete().Remove(CompleteHandle);
        }
        Command.Reset();
        Active.Reset();
    }

private:
    void Start(const TArray<FString>& Args)
    {
        if (TickHandle.IsValid())
        {
            UE_LOG(LogUBMutatorRunner, Error, TEXT("A mutation batch is already running."));
            return;
        }
        if (!FParse::Param(FCommandLine::Get(), TEXT("unattended")) || !GEngine || GIsAutomationTesting)
        {
            UE_LOG(LogUBMutatorRunner, Error, TEXT("UBMut.Run requires an idle unattended editor."));
            return;
        }
        Ids.Reset();
        bPhysical = FParse::Param(FCommandLine::Get(), TEXT("UBMutPhysical"));
        FString Module;
        FParse::Value(FCommandLine::Get(), TEXT("-UBMutModule="), Module, false);
        ModuleName = FName(*Module);
        FString ReportPath;
        if (Args.Num() == 3)
        {
            ReportPath = Args[2];
        }
        else if (Args.Num() == 2)
        {
            FParse::Value(FCommandLine::Get(), TEXT("-UBMutReport="), ReportPath, false);
        }
        if (Args.Num() < 2 || Args.Num() > 3 || !ValidFilter(Args[1]) || !ReadIds(Args[0], Ids) ||
            (bPhysical && (Ids.Num() != 1 || Ids[0] > 1 || ModuleName.IsNone())) ||
            FPaths::IsRelative(ReportPath) || FPaths::FileExists(ReportPath) || FPaths::FileExists(ReportPath + TEXT(".tmp")) ||
            !FPaths::DirectoryExists(FPaths::GetPath(ReportPath)))
        {
            UE_LOG(LogUBMutatorRunner, Error, TEXT("Expected plus-separated IDs, a test name filter, and a new absolute report path."));
            FPlatformMisc::RequestExitWithStatus(false, 2);
            return;
        }
        Filter = Args[1];
        Output = MoveTemp(ReportPath);
        Next = 0;
        RunningId = -1;
        Results.Reset();
        Controller = FModuleManager::LoadModuleChecked<IAutomationControllerModule>("AutomationController").GetAutomationController();
        CompleteHandle = Controller->OnTestsComplete().AddRaw(this, &FUBMutatorRunner::OnComplete);
        TickHandle = FTSTicker::GetCoreTicker().AddTicker(FTickerDelegate::CreateRaw(this, &FUBMutatorRunner::Tick));
    }

    void OnComplete()
    {
        if (RunningId >= 0)
        {
            bResultReady = true;
        }
    }

    bool Tick(float)
    {
        if (RunningId >= 0)
        {
            if (!bResultReady)
            {
                return true;
            }
            if (!Record())
            {
                return Finish(2);
            }
        }
        if (!Ids.IsValidIndex(Next))
        {
            return Finish(0);
        }
        RunningId = Ids[Next++];
        bResultReady = false;
        if (!Save())
        {
            return Finish(2);
        }
        // A physical mutation is already compiled in. Its trial ID is only a report label.
        Active->AsVariable()->Set(bPhysical ? 0 : RunningId, ECVF_SetByCode);
        FlushRenderingCommands();
        if (!GEngine->Exec(nullptr, *FString::Printf(TEXT("Automation RunTests %s"), *Filter)))
        {
            return Finish(2);
        }
        return true;
    }

    bool Record()
    {
        const FCounts Counts = CountTests(*Controller);
        auto Record = MakeShared<FJsonObject>();
        Record->SetNumberField(TEXT("id"), RunningId);
        Record->SetNumberField(TEXT("passed"), Counts.Passed);
        Record->SetNumberField(TEXT("failed"), Counts.Failed);
        Record->SetNumberField(TEXT("incomplete"), Counts.Incomplete);
        Record->SetArrayField(TEXT("tests"), Counts.Tests);
        Results.Add(MakeShared<FJsonValueObject>(Record));
        const bool bValid = Counts.Incomplete == 0 && Counts.Passed + Counts.Failed > 0 &&
            (RunningId != 0 || Counts.Failed == 0);
        RunningId = -1;
        return Save() && bValid;
    }

    bool Save(bool bComplete = false, const FString& LoadedModule = FString()) const
    {
        auto Report = MakeShared<FJsonObject>();
        Report->SetNumberField(TEXT("active"), RunningId);
        Report->SetArrayField(TEXT("results"), Results);
        Report->SetBoolField(TEXT("complete"), bComplete);
        Report->SetStringField(TEXT("module"), LoadedModule);
        FString Text;
        const FString Temp = Output + TEXT(".tmp");
        return FJsonSerializer::Serialize(Report, TJsonWriterFactory<>::Create(&Text)) &&
            FFileHelper::SaveStringToFile(Text, *Temp, FFileHelper::EEncodingOptions::ForceUTF8WithoutBOM) &&
            IFileManager::Get().Move(*Output, *Temp, true, false, false, true);
    }

    bool Finish(uint8 Code)
    {
        Active->AsVariable()->Set(0, ECVF_SetByCode);
        FlushRenderingCommands();
        Controller->OnTestsComplete().Remove(CompleteHandle);
        CompleteHandle.Reset();
        TickHandle.Reset();
        if (Code == 0)
        {
            FString LoadedModule;
#if !IS_MONOLITHIC
            FModuleManager& Modules = FModuleManager::Get();
            if (!ModuleName.IsNone() && Modules.IsModuleLoaded(ModuleName))
            {
                LoadedModule = FPaths::ConvertRelativePathToFull(Modules.GetModuleFilename(ModuleName));
            }
#endif
            if ((bPhysical && LoadedModule.IsEmpty()) || !Save(true, LoadedModule))
            {
                Code = 2;
            }
        }
        FPlatformMisc::RequestExitWithStatus(false, Code);
        return false;
    }

    TUniquePtr<TAutoConsoleVariable<int32>> Active;
    TUniquePtr<FAutoConsoleCommand> Command;
    IAutomationControllerManagerPtr Controller;
    FTSTicker::FDelegateHandle TickHandle;
    FDelegateHandle CompleteHandle;
    FString Filter;
    FString Output;
    TArray<int32> Ids;
    TArray<TSharedPtr<FJsonValue>> Results;
    int32 Next = 0;
    int32 RunningId = -1;
    bool bResultReady = false;
    bool bPhysical = false;
    FName ModuleName;
};

IMPLEMENT_MODULE(FUBMutatorRunner, UBMutatorRunner)
