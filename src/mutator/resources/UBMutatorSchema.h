#pragma once

// Include only in a dedicated mutation build. The editor runner owns the cvar.
#ifndef UBMUT_ON
#include "HAL/IConsoleManager.h"

namespace UBMutatorSchema
{
inline bool IsActive(int32 Id)
{
    // A module may call instrumented code before the runner registers the
    // variable. Don't cache a failed lookup or keep a pointer across reloads.
    const auto* Active = IConsoleManager::Get().FindTConsoleVariableDataInt(TEXT("ubmut.Active"));
    return Active && Active->GetValueOnAnyThread() == Id;
}
}

#define UBMUT_ON(Id) (::UBMutatorSchema::IsActive(Id))
#endif

namespace UBMutatorSchema
{
// `decltype((expr))` checks both the type and the value category. A common
// ternary type could otherwise silently change overload resolution even
// when the mutant is off. A mismatched arm is a build exclusion, not a kill.
template <typename Original, typename Mutant> struct SameType;
template <typename Exact> struct SameType<Exact, Exact> {};
}

#define UBMUT_CHECK(Original, Mutant) \
    ((void)sizeof(::UBMutatorSchema::SameType<decltype(Original), decltype(Mutant)>))
