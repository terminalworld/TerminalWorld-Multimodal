#include "base.h"
#include "field.h"
#include "gbuffer.h"
#include "sim.h"
#include "vmio.h"

#include <getopt.h>

enum { Max_probes = 32, Max_probe_label = 31 };

typedef struct {
  char label[Max_probe_label + 1];
  Usz y;
  Usz x;
} Probe;

static Probe probes[Max_probes];
static Usz probe_count = 0;

static bool parse_probe(char const *argument) {
  if (probe_count >= Max_probes)
    return false;
  Probe *probe = &probes[probe_count];
  char trailing;
  if (sscanf(argument, "%31[^:]:%zu:%zu%c", probe->label, &probe->y,
             &probe->x, &trailing) != 3)
    return false;
  if (probe->label[0] == '\0')
    return false;
  ++probe_count;
  return true;
}

static void print_json_char(unsigned char value) {
  switch (value) {
  case '"':
    fputs("\\\"", stdout);
    break;
  case '\\':
    fputs("\\\\", stdout);
    break;
  case '\b':
    fputs("\\b", stdout);
    break;
  case '\f':
    fputs("\\f", stdout);
    break;
  case '\n':
    fputs("\\n", stdout);
    break;
  case '\r':
    fputs("\\r", stdout);
    break;
  case '\t':
    fputs("\\t", stdout);
    break;
  default:
    if (value < 0x20)
      printf("\\u%04x", (unsigned int)value);
    else
      fputc((int)value, stdout);
  }
}

static void print_probe(Usz tick, Probe const *probe, Glyph glyph) {
  printf("{\"tick\":%zu,\"type\":\"probe\",\"label\":\"", tick);
  for (char const *cursor = probe->label; *cursor; ++cursor)
    print_json_char((unsigned char)*cursor);
  fputs("\",\"glyph\":\"", stdout);
  print_json_char((unsigned char)glyph);
  fputs("\"}\n", stdout);
}

static void print_event(Usz tick, Oevent const *event) {
  printf("{\"tick\":%zu,", tick);
  switch (event->any.oevent_type) {
  case Oevent_type_midi_note: {
    Oevent_midi_note const *note = &event->midi_note;
    printf("\"type\":\"midi_note\",\"channel\":%u,\"octave\":%u,"
           "\"note\":%u,\"velocity\":%u,\"duration\":%u,\"mono\":%s",
           (unsigned int)note->channel, (unsigned int)note->octave,
           (unsigned int)note->note, (unsigned int)note->velocity,
           (unsigned int)note->duration, note->mono ? "true" : "false");
    break;
  }
  case Oevent_type_midi_cc: {
    Oevent_midi_cc const *cc = &event->midi_cc;
    printf("\"type\":\"midi_cc\",\"channel\":%u,\"control\":%u,"
           "\"value\":%u",
           (unsigned int)cc->channel, (unsigned int)cc->control,
           (unsigned int)cc->value);
    break;
  }
  case Oevent_type_midi_pb: {
    Oevent_midi_pb const *pb = &event->midi_pb;
    printf("\"type\":\"midi_pb\",\"channel\":%u,\"lsb\":%u,\"msb\":%u",
           (unsigned int)pb->channel, (unsigned int)pb->lsb,
           (unsigned int)pb->msb);
    break;
  }
  case Oevent_type_osc_ints: {
    Oevent_osc_ints const *osc = &event->osc_ints;
    printf("\"type\":\"osc_ints\",\"glyph\":\"");
    print_json_char((unsigned char)osc->glyph);
    printf("\",\"values\":[");
    for (U8 i = 0; i < osc->count; ++i) {
      if (i)
        fputc(',', stdout);
      printf("%u", (unsigned int)osc->numbers[i]);
    }
    fputc(']', stdout);
    break;
  }
  case Oevent_type_udp_string: {
    Oevent_udp_string const *udp = &event->udp_string;
    printf("\"type\":\"udp_string\",\"value\":\"");
    for (U8 i = 0; i < udp->count; ++i)
      print_json_char((unsigned char)udp->chars[i]);
    fputc('"', stdout);
    break;
  }
  default:
    printf("\"type\":\"unknown\",\"event_type\":%u",
           (unsigned int)event->any.oevent_type);
  }
  fputs("}\n", stdout);
}

static void usage(void) {
  fprintf(stderr,
          "Usage: orca-trace [--ticks N] [--seed N] [--probe L:Y:X] "
          "[--stateless] program.orca\n"
          "  --stateless  restore every cell to its loaded content before each "
          "tick\n");
}

int main(int argc, char **argv) {
  static struct option options[] = {
      {"ticks", required_argument, 0, 't'},
      {"seed", required_argument, 0, 's'},
      {"probe", required_argument, 0, 'p'},
      {"stateless", no_argument, 0, 'l'},
      {"help", no_argument, 0, 'h'},
      {NULL, 0, NULL, 0},
  };
  unsigned long ticks = 1;
  unsigned long seed = 0;
  bool stateless = false;

  for (;;) {
    int option = getopt_long(argc, argv, "t:s:p:lh", options, NULL);
    if (option == -1)
      break;
    switch (option) {
    case 't':
      ticks = strtoul(optarg, NULL, 10);
      break;
    case 's':
      seed = strtoul(optarg, NULL, 10);
      break;
    case 'p':
      if (!parse_probe(optarg)) {
        fprintf(stderr, "Invalid or excessive probe: %s\n", optarg);
        return 2;
      }
      break;
    case 'l':
      stateless = true;
      break;
    case 'h':
      usage();
      return 0;
    default:
      usage();
      return 2;
    }
  }
  if (optind != argc - 1) {
    usage();
    return 2;
  }

  Field field;
  field_init(&field);
  Field_load_error load_error = field_load_file(argv[optind], &field);
  if (load_error != Field_load_error_ok) {
    fprintf(stderr, "File load error: %s\n",
            field_load_error_string(load_error));
    field_deinit(&field);
    return 1;
  }
  for (Usz index = 0; index < probe_count; ++index) {
    Probe const *probe = &probes[index];
    if (probe->y >= field.height || probe->x >= field.width) {
      fprintf(stderr, "Probe outside field: %s:%zu:%zu\n", probe->label,
              probe->y, probe->x);
      field_deinit(&field);
      return 2;
    }
  }

  Mbuf_reusable mbuf;
  mbuf_reusable_init(&mbuf);
  mbuf_reusable_ensure_size(&mbuf, field.height, field.width);
  Oevent_list events;
  oevent_list_init(&events);

  Usz cell_count = field.height * field.width;
  Glyph *pristine = NULL;
  if (stateless) {
    pristine = malloc(cell_count * sizeof(Glyph));
    if (!pristine) {
      fprintf(stderr, "Out of memory\n");
      field_deinit(&field);
      return 1;
    }
    memcpy(pristine, field.buffer, cell_count * sizeof(Glyph));
  }

  for (Usz tick = 0; tick < (Usz)ticks; ++tick) {
    if (stateless)
      memcpy(field.buffer, pristine, cell_count * sizeof(Glyph));
    mbuffer_clear(mbuf.buffer, field.height, field.width);
    oevent_list_clear(&events);
    orca_run(field.buffer, mbuf.buffer, field.height, field.width, tick, &events,
             (Usz)seed);
    for (Usz index = 0; index < events.count; ++index)
      print_event(tick, &events.buffer[index]);
    for (Usz index = 0; index < probe_count; ++index) {
      Probe const *probe = &probes[index];
      print_probe(tick, probe, field.buffer[probe->y * field.width + probe->x]);
    }
  }

  free(pristine);
  oevent_list_deinit(&events);
  mbuf_reusable_deinit(&mbuf);
  field_deinit(&field);
  return 0;
}
