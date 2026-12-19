/* Private Windows process probe. No shell, executable lookup or spawning.
   words is the process command converted as one strict UTF-8 span to UTF-16,
   including its embedded and final zeroes. The caller owns both disjoint
   buffers. A successful result includes the terminator in its unit count. */
#include <stddef.h>
#include <stdint.h>

#define UNI_PROCESS_LINE_UNITS 32767

static size_t uni_process_windows_line(const uint16_t *words, size_t count,
                                       uint16_t *line, size_t room) {
    if (!room) return 0;
    if (room>UNI_PROCESS_LINE_UNITS) room=UNI_PROCESS_LINE_UNITS;
    size_t used=0;
    /* Even before quoting, each separator needs one unit. */
    if (!count || count>room || !words[0] || words[count-1]) goto failed;
#define UNI_PROCESS_PUT(c) do { if (used==room) goto failed; line[used++]=(c); } while (0)
    for (size_t start=0, end; start<count; start=end+1) {
        int quote=!words[start];
        for (end=start; words[end]; ++end) {
            if (words[end]==' ' || words[end]=='\t') quote=1;
            /* The CRT parses the program name separately. Backslashes are
               literal even before its closing quote. */
            if (!start && words[end]=='"') goto failed;
        }
        if (start) UNI_PROCESS_PUT(' ');
        if (quote) UNI_PROCESS_PUT('"');
        size_t slashes=0;
        for (size_t at=start; at<end; ++at) {
            uint16_t c=words[at];
            if (c=='"') {
                /* Double the preceding backslashes, then escape this quote. */
                for (size_t i=0; i<=slashes; ++i) UNI_PROCESS_PUT('\\');
            }
            UNI_PROCESS_PUT(c);
            slashes=c=='\\' ? slashes+1 : 0;
        }
        if (quote) {
            if (start) for (size_t i=0; i<slashes; ++i) UNI_PROCESS_PUT('\\');
            UNI_PROCESS_PUT('"');
        }
    }
    UNI_PROCESS_PUT(0);
#undef UNI_PROCESS_PUT
    return used;
failed:
    line[0]=0;
    return 0;
}
