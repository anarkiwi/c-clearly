/* Exercise PNG predictors and decoder chunk dispatch. */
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

static int check_chunks(void) {
  const unsigned char pixel[] = {12, 34, 56, 255};
  const struct {
    char type[5];
    unsigned read_text, expected;
  } cases[] = {{"gAMA", 1, 0},  {"tIME", 1, 73}, {"pHYs", 1, 74},
               {"sRGB", 1, 98}, {"tEXt", 1, 89}, {"tEXt", 0, 57}};
  LodePNGState state;
  unsigned char *png = NULL;
  size_t size = 0;
  lodepng_state_init(&state);
  state.info_png.gama_defined = 1;
  state.info_png.gama_gamma = 45455;
  unsigned error = lodepng_encode(&png, &size, pixel, 1, 1, &state);
  lodepng_state_cleanup(&state);
  unsigned char *chunk =
      error ? NULL : lodepng_chunk_find(png, png + size, "gAMA");
  int failed = !chunk;
  for (size_t i = 0; !failed && i < sizeof cases / sizeof *cases; ++i) {
    /* Keep the original CRC so a missed break masks the chunk error. */
    memcpy(chunk + 4, cases[i].type, 4);
    unsigned char *out = NULL;
    unsigned w, h;
    lodepng_state_init(&state);
    state.decoder.read_text_chunks = cases[i].read_text;
    error = lodepng_decode(&out, &w, &h, &state, png, size);
    failed = error != cases[i].expected ||
             (!error &&
              (!out || w != 1 || h != 1 || memcmp(pixel, out, sizeof pixel))) ||
             fwrite(&error, sizeof error, 1, stdout) != 1;
    if (failed)
      fprintf(stderr, "PNG %s: expected %u, got %u\n", cases[i].type,
              cases[i].expected, error);
    lodepng_free(out);
    lodepng_state_cleanup(&state);
  }
  lodepng_free(png);
  return failed;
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
  return check_chunks();
}
