#include "base.h"
#include "field.h"
#include "gbuffer.h"
#include "sim.h"
#include "vmio.h"

#include <getopt.h>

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
          "Usage: orca-trace [--ticks N] [--seed N] program.orca\n");
}

int main(int argc, char **argv) {
  static struct option options[] = {
      {"ticks", required_argument, 0, 't'},
      {"seed", required_argument, 0, 's'},
      {"help", no_argument, 0, 'h'},
      {NULL, 0, NULL, 0},
  };
  unsigned long ticks = 1;
  unsigned long seed = 0;

  for (;;) {
    int option = getopt_long(argc, argv, "t:s:h", options, NULL);
    if (option == -1)
      break;
    switch (option) {
    case 't':
      ticks = strtoul(optarg, NULL, 10);
      break;
    case 's':
      seed = strtoul(optarg, NULL, 10);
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

  Mbuf_reusable mbuf;
  mbuf_reusable_init(&mbuf);
  mbuf_reusable_ensure_size(&mbuf, field.height, field.width);
  Oevent_list events;
  oevent_list_init(&events);

  for (Usz tick = 0; tick < (Usz)ticks; ++tick) {
    mbuffer_clear(mbuf.buffer, field.height, field.width);
    oevent_list_clear(&events);
    orca_run(field.buffer, mbuf.buffer, field.height, field.width, tick, &events,
             (Usz)seed);
    for (Usz index = 0; index < events.count; ++index)
      print_event(tick, &events.buffer[index]);
  }

  oevent_list_deinit(&events);
  mbuf_reusable_deinit(&mbuf);
  field_deinit(&field);
  return 0;
}
