// CFLAGS: -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=2
/* Group lifecycle: g_longjmp.c built the way distributions build their
 * packages. With _FORTIFY_SOURCE the three jump functions are one,
 * __longjmp_chk (run.sh checks that this binary references it). */
#include "g_longjmp.c"
