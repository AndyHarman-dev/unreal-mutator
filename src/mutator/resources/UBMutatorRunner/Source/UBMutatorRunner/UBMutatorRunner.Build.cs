using UnrealBuildTool;

public class UBMutatorRunner : ModuleRules
{
    public UBMutatorRunner(ReadOnlyTargetRules Target) : base(Target)
    {
        PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;
        PrivateDependencyModuleNames.AddRange(new[] {
            "Core", "CoreUObject", "Engine", "AutomationController", "Json", "RenderCore"
        });
    }
}
