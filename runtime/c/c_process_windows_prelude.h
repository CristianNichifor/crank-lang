/* The main runtime already declares the performance counters using ABI-
   compatible integer pointers. Keep the SDK prototypes in their own names. */
#if UNI_THREADS
/* The Win32 pool likewise declares just the APIs it needs in c_runtime.h. */
#define AcquireSRWLockExclusive uni_sdk_AcquireSRWLockExclusive
#define ReleaseSRWLockExclusive uni_sdk_ReleaseSRWLockExclusive
#define SleepConditionVariableSRW uni_sdk_SleepConditionVariableSRW
#define WakeConditionVariable uni_sdk_WakeConditionVariable
#define WakeAllConditionVariable uni_sdk_WakeAllConditionVariable
#define CreateThread uni_sdk_CreateThread
#endif
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#define QueryPerformanceCounter uni_sdk_QueryPerformanceCounter
#define QueryPerformanceFrequency uni_sdk_QueryPerformanceFrequency
#include <windows.h>
#undef QueryPerformanceCounter
#undef QueryPerformanceFrequency

#if UNI_THREADS
#undef AcquireSRWLockExclusive
#undef ReleaseSRWLockExclusive
#undef SleepConditionVariableSRW
#undef WakeConditionVariable
#undef WakeAllConditionVariable
#undef CreateThread
#endif
