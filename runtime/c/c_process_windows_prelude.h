/* The main runtime already declares the performance counters using ABI-
   compatible integer pointers. Keep the SDK prototypes in their own names. */
#if UNI_THREADS
#error The private Windows process experiment requires a single-threaded build.
#endif
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#define QueryPerformanceCounter uni_sdk_QueryPerformanceCounter
#define QueryPerformanceFrequency uni_sdk_QueryPerformanceFrequency
#include <windows.h>
#undef QueryPerformanceCounter
#undef QueryPerformanceFrequency
