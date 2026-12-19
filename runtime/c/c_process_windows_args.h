/* Windows process argument encoding. No shell, executable lookup or spawning.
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

/* Decode the whole command, including NUL separators. Only Unicode scalar
   values in shortest form are accepted. A valid command needs at most
   three input bytes per UTF-16 unit, even before quoting. */
static size_t uni_process_windows_command(const uint8_t *input, size_t bytes,
                                          uint16_t *words, size_t capacity,
                                          uint16_t *line, size_t room) {
    if (!room) return 0;
    line[0]=0;
    if (bytes>3*UNI_PROCESS_LINE_UNITS) return 0;
    if (capacity>UNI_PROCESS_LINE_UNITS) capacity=UNI_PROCESS_LINE_UNITS;
    size_t count=0;
    for (size_t i=0; i<bytes;) {
        uint32_t c=input[i++];
        if (c>=0x80) {
            if (c<0xc2 || c>0xf4) return 0;
            unsigned extra=c<0xe0 ? 1 : c<0xf0 ? 2 : 3;
            if (extra>bytes-i) return 0;
            c &= 0x3fU >> extra;
            for (unsigned j=0; j<extra; ++j) {
                uint8_t next=input[i++];
                if ((next&0xc0)!=0x80) return 0;
                c=(c<<6) | (next&0x3f);
            }
            if ((extra==2 && c<0x800) || (extra==3 && c<0x10000) ||
                (c>=0xd800 && c<=0xdfff) || c>0x10ffff) return 0;
        }
        if (c>0xffff) {
            if (capacity-count<2) return 0;
            c-=0x10000;
            words[count++]=(uint16_t)(0xd800+(c>>10));
            words[count++]=(uint16_t)(0xdc00+(c&0x3ff));
        } else {
            if (count==capacity) return 0;
            words[count++]=(uint16_t)c;
        }
    }
    return uni_process_windows_line(words,count,line,room);
}
