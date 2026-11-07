#!/usr/bin/env python3
"""Check actual MRT wrapper behavior at indexed append and capacity boundaries."""
from pathlib import Path
import subprocess
import tempfile

project = Path(__file__).resolve().parent.parent
source = (project / 'patches/ps5-draw-batching/platform/ps5_agc_runtime_backend.c').read_text()
start = source.index('static unsigned\nps5_agc_register_index_slot')
end = source.index('\nstatic bool\nps5_agc_emit', start)
helpers = source[start:end]
wrapper_start = source.index('static uint32_t *\nps5_agc_set_cx_mrt(')
wrapper_end = source.index('\nint\nps5_agc_gate2_set_instance_count', wrapper_start)
wrapper = source[wrapper_start:wrapper_end]
fixture = r'''#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#define PS5_AGC_CX_RECORD_CAPACITY 256u
struct ps5_agc_register { uint16_t offset, padding; uint32_t value; };
struct ps5_agc_register_index_entry { uint16_t offset, row; };
struct ps5_agc_register_index {
    struct ps5_agc_register_index_entry entries[PS5_AGC_CX_RECORD_CAPACITY];
};
static int ps5_agc_find_register(const struct ps5_agc_register *, uint32_t,
                                 uint16_t,
                                 const struct ps5_agc_register_index *);
static int reference_find(const struct ps5_agc_register *records,
                          uint32_t count, uint16_t offset) {
    for (uint32_t row = 0; row < count; ++row)
        if (records[row].offset == offset)
            return (int)row;
    return -1;
}
'''
wrapper_context = r'''static void *ps5_agc_mrt_targets[8];
static uint32_t ps5_agc_mrt_blend[8], ps5_agc_mrt_color_info[8];
static uint32_t ps5_agc_mrt_attrib2[8], ps5_agc_mrt_views[8];
static uint32_t ps5_agc_mrt_pitches[8], ps5_agc_mrt_mask;
static unsigned ps5_agc_mrt_count, ps5_agc_mrt_samples;
static bool ps5_agc_dual_source_blend, ps5_agc_occlusion_precise;
static void *ps5_agc_occlusion_query;
static bool ps5_agc_clip_control_valid, ps5_agc_vs_out_control_valid;
static uint32_t ps5_agc_clip_control, ps5_agc_vs_out_control;
static bool ps5_agc_multisample_enable, ps5_agc_sample_shading;
static bool ps5_agc_poly_line_smooth, ps5_agc_alpha_to_coverage;
static uint32_t ps5_agc_sample_mask, ps5_agc_depth_width, ps5_agc_depth_height;
static const void *ps5_agc_border_color_table;
static struct ps5_agc_register captured_records[PS5_AGC_CX_RECORD_CAPACITY];
static uint32_t captured_count, callback_count, callback_token;
static uint32_t *capture_set_cx(void *command, const void *table,
                                uint32_t count) {
    if (count > PS5_AGC_CX_RECORD_CAPACITY)
        return NULL;
    memcpy(captured_records, table, count * sizeof(captured_records[0]));
    captured_count = count;
    ++callback_count;
    return (uint32_t *)command;
}
static uint32_t *(*ps5_agc_set_cx)(void *, const void *, uint32_t) =
    capture_set_cx;
'''
main = r'''
int main(void) {
    struct ps5_agc_register records[257] = {{0}};
    struct ps5_agc_register_index index;
    uint32_t count = PS5_AGC_CX_RECORD_CAPACITY;

    /* All 256 slots fill, and the offset range includes UINT16_MAX. */
    for (uint32_t row = 0; row < count; ++row)
        records[row] = (struct ps5_agc_register){(uint16_t)(row * 257u), 0, row};
    ps5_agc_register_index_build(&index, records, count);
    for (uint32_t row = 0; row < count; ++row)
        assert(ps5_agc_find_register(records, count, records[row].offset, &index) ==
               reference_find(records, count, records[row].offset));
    assert(records[255].offset == UINT16_MAX);
    assert(ps5_agc_find_register(records, count, 0x1234u, &index) == -1);

    /* Duplicate offsets retain the linear lookup's first-match rule. */
    records[255].offset = records[7].offset;
    ps5_agc_register_index_build(&index, records, count);
    assert(ps5_agc_find_register(records, count, records[7].offset, &index) == 7);
    records[7].value = 0xabcdef01u;
    assert(records[ps5_agc_find_register(records, count, records[7].offset,
                                          &index)].value == 0xabcdef01u);
    assert(ps5_agc_replace_or_append_register(records, &count, records[7].offset,
                                               0x12345678u, &index) == 0);
    assert(records[7].value == 0x12345678u && records[255].value == 255u);
    assert(ps5_agc_replace_or_append_register(records, &count, 0x1234u,
                                               9u, &index) == -1);
    assert(count == PS5_AGC_CX_RECORD_CAPACITY);

    /* A bounded table can append via both paths and exposes live appended rows. */
    count = PS5_AGC_CX_RECORD_CAPACITY - 2u;
    for (uint32_t row = 0; row < count; ++row)
        records[row] = (struct ps5_agc_register){(uint16_t)row, 0, row};
    ps5_agc_register_index_build(&index, records, count);
    assert(ps5_agc_replace_or_append_register(records, &count, 0xff00u,
                                               10u, &index) == 0);
    assert(ps5_agc_find_register(records, count, 0xff00u, &index) == 254);
    assert(ps5_agc_replace_or_append_register(records, &count, 0xff00u,
                                               11u, &index) == 0);
    assert(count == 255u && records[254].value == 11u);
    records[count] = (struct ps5_agc_register){UINT16_MAX, 0, 12u};
    ps5_agc_register_index_add(&index, records[count].offset, (uint16_t)count);
    ++count;
    assert(ps5_agc_find_register(records, count, UINT16_MAX, &index) == 255);

    /* Oversized inputs retain the original full-range linear path. */
    records[256] = (struct ps5_agc_register){0xbeefu, 0, 13u};
    assert(ps5_agc_find_register(records, 257u, 0xbeefu, NULL) == 256);
    assert(ps5_agc_find_register(records, 257u, 0xff00u, NULL) == 254);
    test_mrt_wrapper_boundary();
}
'''
wrapper_tests = r'''
static void reset_mrt_state(void) {
    memset(ps5_agc_mrt_targets, 0, sizeof(ps5_agc_mrt_targets));
    memset(ps5_agc_mrt_blend, 0, sizeof(ps5_agc_mrt_blend));
    memset(ps5_agc_mrt_color_info, 0, sizeof(ps5_agc_mrt_color_info));
    memset(ps5_agc_mrt_attrib2, 0, sizeof(ps5_agc_mrt_attrib2));
    memset(ps5_agc_mrt_views, 0, sizeof(ps5_agc_mrt_views));
    memset(ps5_agc_mrt_pitches, 0, sizeof(ps5_agc_mrt_pitches));
    ps5_agc_mrt_targets[0] = (void *)(uintptr_t)0x10000000u;
    ps5_agc_mrt_targets[1] = (void *)(uintptr_t)0x20000000u;
    ps5_agc_mrt_color_info[0] = 0x8028u;
    ps5_agc_mrt_color_info[1] = 0x8004u;
    ps5_agc_mrt_count = 2;
    ps5_agc_mrt_samples = 1;
    ps5_agc_mrt_pitches[0] = 1;
    ps5_agc_mrt_pitches[1] = 1;
    ps5_agc_mrt_mask = 0xfu;
    ps5_agc_dual_source_blend = false;
    ps5_agc_occlusion_query = NULL;
    ps5_agc_occlusion_precise = false;
    ps5_agc_clip_control_valid = false;
    ps5_agc_clip_control = 0;
    ps5_agc_vs_out_control_valid = false;
    ps5_agc_vs_out_control = 0;
    ps5_agc_multisample_enable = false;
    ps5_agc_sample_shading = false;
    ps5_agc_poly_line_smooth = false;
    ps5_agc_alpha_to_coverage = false;
    ps5_agc_sample_mask = 0xffffu;
    ps5_agc_depth_width = 1280;
    ps5_agc_depth_height = 720;
    ps5_agc_border_color_table = NULL;
    captured_count = callback_count = 0;
}

static void populate_mrt_records(struct ps5_agc_register *records,
                                 uint32_t count) {
    static const uint16_t target0_offsets[16] = {
        0x318, 0x31b, 0x31c, 0x31d, 0x31e, 0x31f, 0x321, 0x323,
        0x324, 0x325, 0x390, 0x398, 0x3a0, 0x3a8, 0x3b0, 0x3b8,
    };
    static const uint16_t sample_offsets[15] = {
        0x0201, 0x0293, 0x01b8, 0x0292, 0x02f7, 0x02f5, 0x02f6,
        0x02f8, 0x02dc, 0x030e, 0x030f, 0x02fe, 0x0302, 0x0306,
        0x030a,
    };
    for (uint32_t i = 0; i < 257; ++i)
        records[i] = (struct ps5_agc_register){
            (uint16_t)(0xf000u + i), 0, UINT32_C(0xcafe0000) | i};
    for (uint32_t i = 0; i < count; ++i)
        records[i] = (struct ps5_agc_register){
            (uint16_t)(0x5000u + i), 0, UINT32_C(0x70000000) | i};

    uint32_t row = 0;
    for (unsigned i = 0; i < 16; ++i) {
        uint32_t value = target0_offsets[i] == 0x3b8u
                           ? UINT32_C(0xfedcba98)
                         : target0_offsets[i] == 0x31du
                           ? UINT32_C(0x67)
                         : UINT32_C(0x10000000) | i;
        records[row++] = (struct ps5_agc_register){
            target0_offsets[i], 0, value};
    }
    records[row++] = (struct ps5_agc_register){0x02d5u, 0, 0};
    records[row++] = (struct ps5_agc_register){0x032cu, 0, 0x1234u};
    records[row++] = (struct ps5_agc_register){0x032cu, 0, 0x5678u};
    for (unsigned i = 0; i < 15; ++i)
        records[row++] = (struct ps5_agc_register){sample_offsets[i], 0, 0};
    for (; row < count; ++row)
        records[row] = (struct ps5_agc_register){
            (uint16_t)(0x5000u + row), 0, UINT32_C(0x70000000) | row};
}

static void test_mrt_wrapper_boundary(void) {
    struct ps5_agc_register records[257];
    uint32_t *result;

    /* One MRT clone fills row 255; later layout lookup must find it. */
    reset_mrt_state();
    populate_mrt_records(records, 240);
    result = ps5_agc_set_cx_mrt(&callback_token, records, 240);
    assert(result == &callback_token && callback_count == 1);
    assert(captured_count == PS5_AGC_CX_RECORD_CAPACITY);
    assert(captured_records[255].offset == 0x03b9u);
    assert(captured_records[255].value == UINT32_C(0xfd000000));
    assert(captured_records[16].offset == 0x02d5u &&
           captured_records[16].value == 0);
    assert(captured_records[100].offset == 0x5064u &&
           captured_records[100].value == UINT32_C(0x70000064));

    /* A pre-existing destination wins over both its duplicate and the clone. */
    assert(reference_find(captured_records, captured_count, 0x032cu) == 17);
    assert(captured_records[17].value == 0x21234u);
    assert(captured_records[18].value == 0x5678u);
    assert(captured_records[243].offset == 0x032cu);
    assert(captured_records[243].value == 0x67u);
    assert(records[256].offset == 0xf100u);
    assert(records[256].value == UINT32_C(0xcafe0100));

    /* A 241-row input cannot append 16 rows or write beyond its capacity. */
    reset_mrt_state();
    populate_mrt_records(records, 241);
    struct ps5_agc_register tail[16];
    memcpy(tail, records + 241, sizeof(tail));
    result = ps5_agc_set_cx_mrt(&callback_token, records, 241);
    assert(result == &callback_token && callback_count == 1);
    assert(captured_count == 241);
    assert(reference_find(captured_records, captured_count, 0x03b9u) == -1);
    for (unsigned i = 0; i < 16; ++i)
        assert(memcmp(&records[241 + i], &tail[i], sizeof(tail[i])) == 0);
}
'''
with tempfile.TemporaryDirectory() as directory:
    source_file = Path(directory) / 'register-index.c'
    binary = Path(directory) / 'register-index'
    source_file.write_text(fixture + helpers + wrapper_context + wrapper +
                           wrapper_tests + main)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    str(source_file), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
