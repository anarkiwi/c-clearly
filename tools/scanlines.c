/* Exercise the internal PNG predictors in the selected C translation unit. */
#include "lodepng.c"
#include <stdio.h>
#include <string.h>

static int check(size_t width, unsigned char type, size_t size,
                 const unsigned char *line, const unsigned char *previous) {
  unsigned char encoded[size], decoded[size];
  filterScanline(encoded, line, previous, size, width, type);
  if (fwrite(encoded, 1, size, stdout) != size)
    return 1;
  if (unfilterScanline(decoded, encoded, previous, width, type, size) ||
      memcmp(line, decoded, size))
    return 1;
  return unfilterScanline(encoded, encoded, previous, width, type, size) ||
         memcmp(line, encoded, size);
}

int main(void) {
  const size_t widths[] = {1, 2, 3, 4, 6, 8};
  unsigned char line[256], previous[sizeof line];
  for (size_t i = 0; i < sizeof line; ++i) {
    line[i] = (unsigned char)(i * i + 17 * i);
    previous[i] = (unsigned char)(255 - i);
  }
  for (size_t i = 0; i < sizeof widths / sizeof *widths; ++i) {
    const size_t width = widths[i];
    for (size_t size = width; size <= sizeof line; size += width)
      for (unsigned char type = 0; type <= 4; ++type)
        if (check(width, type, size, line, NULL) ||
            check(width, type, size, line, previous)) {
          fprintf(stderr,
                  "PNG filter %u failed for bytewidth %zu, length %zu\n",
                  (unsigned)type, width, size);
          return 1;
        }
  }
  return 0;
}
