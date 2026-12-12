"""Functions and variables of the C library that an export extern "C" fn may not replace.

A definition of the same name either conflicts with the libc headers that the
runtime includes or, worse, links and takes the calls that the runtime and the
host make. The list is what glibc declares in the ISO C headers and in
unistd.h, fcntl.h, sys/stat.h, dirent.h, sched.h and strings.h; names that
start with pthread_ are refused by that prefix.
"""

C_LIBRARY_NAMES = frozenset("""
abort abs access acct acos acosf acosh acoshf acoshl acosl acospi acospif acospil alarm aligned_alloc alloca alphasort
arc4random arc4random_buf arc4random_uniform asctime asctime_r asin asinf asinh asinhf asinhl asinl asinpi asinpif
asinpil asprintf at_quick_exit atan atan2 atan2f atan2l atan2pi atan2pif atan2pil atanf atanh atanhf atanhl atanl
atanpi atanpif atanpil atexit atof atoi atol atoll basename bcmp bcopy brk bsearch btowc bzero call_once calloc
canonicalize canonicalize_file_name canonicalizef canonicalizel cbrt cbrtf cbrtl ceil ceilf ceill chdir chmod chown
chroot clearenv clearerr clearerr_unlocked clock clock_adjtime clock_getcpuclockid clock_getres clock_gettime
clock_nanosleep clock_settime clone close close_range closedir closefrom compoundn compoundnf compoundnl confstr
copy_file_range copysign copysignf copysignl cos cosf cosh coshf coshl cosl cospi cospif cospil creat crypt ctermid
ctime ctime_r cuserid daddl daemon daylight ddivl dfmal difftime dirfd div dmull dprintf drand48 drand48_r drem dremf
dreml dsqrtl dsubl dup dup2 dup3 duplocale dysize eaccess ecvt ecvt_r endusershell environ erand48 erand48_r erf erfc
erfcf erfcl erff erfl euidaccess execl execle execlp execv execve execveat execvp execvpe exit exp exp10 exp10f exp10l
exp10m1 exp10m1f exp10m1l exp2 exp2f exp2l exp2m1 exp2m1f exp2m1l expf expl explicit_bzero expm1 expm1f expm1l fabs
fabsf fabsl faccessat fadd faddl fallocate fchdir fchmod fchmodat fchown fchownat fclose fcloseall fcntl fcvt fcvt_r
fdatasync fdim fdimf fdiml fdiv fdivl fdopen fdopendir feclearexcept fedisableexcept feenableexcept fegetenv
fegetexcept fegetexceptflag fegetmode fegetround feholdexcept feof feof_unlocked feraiseexcept ferror ferror_unlocked
fesetenv fesetexcept fesetexceptflag fesetmode fesetround fetestexcept fetestexceptflag feupdateenv fexecve fflush
fflush_unlocked ffma ffmal ffs ffsl ffsll fgetc fgetc_unlocked fgetpos fgets fgets_unlocked fgetwc fgetwc_unlocked
fgetws fgetws_unlocked fileno fileno_unlocked finite finitef finitel flockfile floor floorf floorl fma fmaf fmal fmax
fmaxf fmaximum fmaximum_mag fmaximum_mag_num fmaximum_mag_numf fmaximum_mag_numl fmaximum_magf fmaximum_magl
fmaximum_num fmaximum_numf fmaximum_numl fmaximumf fmaximuml fmaxl fmaxmag fmaxmagf fmaxmagl fmemopen fmin fminf
fminimum fminimum_mag fminimum_mag_num fminimum_mag_numf fminimum_mag_numl fminimum_magf fminimum_magl fminimum_num
fminimum_numf fminimum_numl fminimumf fminimuml fminl fminmag fminmagf fminmagl fmod fmodf fmodl fmul fmull fopen
fopencookie fork fpathconf fprintf fputc fputc_unlocked fputs fputs_unlocked fputwc fputwc_unlocked fputws
fputws_unlocked fread fread_unlocked free free_aligned_sized free_sized freelocale freopen frexp frexpf frexpl fromfp
fromfpf fromfpl fromfpx fromfpxf fromfpxl fscanf fseek fseeko fsetpos fsqrt fsqrtl fstat fstatat fsub fsubl fsync
ftell ftello ftruncate ftrylockfile funlockfile futimens fwide fwprintf fwrite fwrite_unlocked fwscanf gamma gammaf
gammal gcvt get_current_dir_name getc getc_unlocked getchar getchar_unlocked getcontext getcpu getcwd getdate
getdate_err getdate_r getdelim getdirentries getdomainname getdtablesize getegid getentropy getenv geteuid getgid
getgroups gethostid gethostname getline getloadavg getlogin getlogin_r getopt getpagesize getpass getpayload
getpayloadf getpayloadl getpgid getpgrp getpid getppid getpt getresgid getresuid getsid getsubopt gettid getuid
getumask getusershell getw getwc getwc_unlocked getwchar getwchar_unlocked getwd gmtime gmtime_r grantpt group_member
gsignal hypot hypotf hypotl ilogb ilogbf ilogbl imaxabs imaxdiv index initstate initstate_r isalnum isalpha isascii
isatty isblank iscntrl isctype isdigit isgraph isinf isinff isinfl islower isnan isnanf isnanl isprint ispunct isspace
isupper iswalnum iswalpha iswblank iswcntrl iswctype iswdigit iswgraph iswlower iswprint iswpunct iswspace iswupper
iswxdigit isxdigit j0 j0f j0l j1 j1f j1l jn jnf jnl jrand48 jrand48_r kill killpg labs lchmod lchown lcong48 lcong48_r
ldexp ldexpf ldexpl ldiv lgamma lgamma_r lgammaf lgammaf_r lgammal lgammal_r link linkat llabs lldiv llogb llogbf
llogbl llrint llrintf llrintl llround llroundf llroundl localeconv localtime localtime_r lockf log log10 log10f log10l
log10p1 log10p1f log10p1l log1p log1pf log1pl log2 log2f log2l log2p1 log2p1f log2p1l logb logbf logbl logf logl logp1
logp1f logp1l longjmp lrand48 lrand48_r lrint lrintf lrintl lround lroundf lroundl lseek lstat makecontext malloc
mblen mbrlen mbrtowc mbsinit mbsnrtowcs mbsrtowcs mbstowcs mbtowc memalignment memccpy memchr memcmp memcpy memfrob
memmem memmove mempcpy memrchr memset memset_explicit mkdir mkdirat mkdtemp mkfifo mkfifoat mknod mknodat mkostemp
mkostemps mkstemp mkstemps mktemp mktime modf modff modfl mrand48 mrand48_r name_to_handle_at nan nanf nanl nanosleep
nearbyint nearbyintf nearbyintl newlocale nextafter nextafterf nextafterl nextdown nextdownf nextdownl nexttoward
nexttowardf nexttowardl nextup nextupf nextupl nice nrand48 nrand48_r obstack_printf obstack_vprintf on_exit open
open_by_handle_at open_memstream open_wmemstream openat openat2 opendir optarg opterr optind optopt pathconf pause
pclose perror pipe pipe2 popen posix_fadvise posix_fallocate posix_memalign posix_openpt pow powf powl pown pownf
pownl powr powrf powrl pread printf profil program_invocation_name program_invocation_short_name pselect psiginfo
psignal ptsname ptsname_r putc putc_unlocked putchar putchar_unlocked putenv puts putw putwc putwc_unlocked putwchar
putwchar_unlocked pwrite qecvt qecvt_r qfcvt qfcvt_r qgcvt qsort qsort_r quick_exit raise rand rand_r random random_r
rawmemchr read readahead readdir readdir_r readlink readlinkat realloc reallocarray realpath remainder remainderf
remainderl remove remquo remquof remquol rename renameat renameat2 revoke rewind rewinddir rindex rint rintf rintl
rmdir rootn rootnf rootnl round roundeven roundevenf roundevenl roundf roundl rpmatch rsqrt rsqrtf rsqrtl sbrk scalb
scalbf scalbl scalbln scalblnf scalblnl scalbn scalbnf scalbnl scandir scandirat scanf sched_get_priority_max
sched_get_priority_min sched_getaffinity sched_getattr sched_getcpu sched_getparam sched_getscheduler
sched_rr_get_interval sched_setaffinity sched_setattr sched_setparam sched_setscheduler sched_yield secure_getenv
seed48 seed48_r seekdir select setbuf setbuffer setcontext setdomainname setegid setenv seteuid setgid sethostid
sethostname setjmp setlinebuf setlocale setlogin setns setpayload setpayloadf setpayloadl setpayloadsig setpayloadsigf
setpayloadsigl setpgid setpgrp setregid setresgid setresuid setreuid setsid setstate setstate_r setuid setusershell
setvbuf sigabbrev_np sigaction sigaddset sigaltstack sigandset sigblock sigdelset sigdescr_np sigemptyset sigfillset
siggetmask sighold sigignore siginterrupt sigisemptyset sigismember siglongjmp signal signgam significand significandf
significandl sigorset sigpause sigpending sigprocmask sigqueue sigrelse sigreturn sigset sigsetmask sigstack
sigsuspend sigtimedwait sigwait sigwaitinfo sin sincos sincosf sincosl sinf sinh sinhf sinhl sinl sinpi sinpif sinpil
sleep snprintf splice sprintf sqrt sqrtf sqrtl srand srand48 srand48_r srandom srandom_r sscanf ssignal stat statx
stderr stdin stdout stpcpy stpncpy strcasecmp strcasestr strcat strchr strchrnul strcmp strcoll strcpy strcspn strdup
strerror strerror_r strerrordesc_np strerrorname_np strfromd strfromf strfroml strfry strftime strlcat strlcpy strlen
strncasecmp strncat strncmp strncpy strndup strnlen strpbrk strptime strrchr strsep strsignal strspn strstr strtod
strtof strtoimax strtok strtok_r strtol strtold strtoll strtoq strtoul strtoull strtoumax strtouq strverscmp strxfrm
swab swapcontext swprintf swscanf symlink symlinkat sync sync_file_range syncfs syscall sysconf system sysv_signal tan
tanf tanh tanhf tanhl tanl tanpi tanpif tanpil tcgetpgrp tcsetpgrp tee telldir tempnam tgamma tgammaf tgammal tgkill
time timegm timelocal timer_create timer_delete timer_getoverrun timer_gettime timer_settime timespec_get
timespec_getres timezone tmpfile tmpnam tmpnam_r toascii tolower totalorder totalorderf totalorderl totalordermag
totalordermagf totalordermagl toupper towctrans towlower towupper trunc truncate truncf truncl ttyname ttyname_r
ttyslot tzname tzset uabs ualarm ufromfp ufromfpf ufromfpl ufromfpx ufromfpxf ufromfpxl ulabs ullabs umask umaxabs
ungetc ungetwc unlink unlinkat unlockpt unsetenv unshare uselocale usleep utimensat valloc vasprintf vdprintf
versionsort vfork vfprintf vfscanf vfwprintf vfwscanf vhangup vmsplice vprintf vscanf vsnprintf vsprintf vsscanf
vswprintf vswscanf vwprintf vwscanf wcpcpy wcpncpy wcrtomb wcscasecmp wcscat wcschr wcschrnul wcscmp wcscoll wcscpy
wcscspn wcsdup wcsftime wcslcat wcslcpy wcslen wcsncasecmp wcsncat wcsncmp wcsncpy wcsnlen wcsnrtombs wcspbrk wcsrchr
wcsrtombs wcsspn wcsstr wcstod wcstof wcstoimax wcstok wcstol wcstold wcstoll wcstombs wcstoq wcstoul wcstoull
wcstoumax wcstouq wcswcs wcswidth wcsxfrm wctob wctomb wctrans wctype wcwidth wmemchr wmemcmp wmemcpy wmemmove
wmempcpy wmemset wprintf write wscanf y0 y0f y0l y1 y1f y1l yn ynf ynl
""".split())
