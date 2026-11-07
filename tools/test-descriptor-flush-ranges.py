#!/usr/bin/env python3
"""Exercise canonical flush loop and descriptor range updates with a cache oracle."""
from pathlib import Path
import subprocess
import tempfile
from cache_flush_test_fixture import intercepted_header

ROOT = Path(__file__).resolve().parents[1]
source = (ROOT / 'patches/ps5-draw-batching/ps5_screen.c').read_text()

def function(name):
    start = source.index(name + '(')
    begin = source.index('{', start)
    depth = 1
    end = begin + 1
    while depth:
        depth += (source[end] == '{') - (source[end] == '}')
        end += 1
    return source[start:end]

flush = function('ps5_flush_gpu_data_group')
accumulator_start = source.index('struct ps5_descriptor_flush_range {')
accumulator_end = source.index('static void\nps5_flush_gpu_data(', accumulator_start)
accumulator = source[accumulator_start:accumulator_end]
program = r'''
#include <assert.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#define MIN2(a,b) ((a)<(b)?(a):(b))
#define MAX2(a,b) ((a)>(b)?(a):(b))
#define PS5_CPU_PROFILE_CLOCK() 0
#define PS5_CPU_PROFILE_ADD(field,value) ((void)0)
enum ps5_flush_group { PS5_FLUSH_DESCRIPTOR, PS5_FLUSH_UNIFORM };
#include <string.h>
#include <stdbool.h>
unsigned detect_calls; bool test_support;
static uintptr_t recorded[1024];
static unsigned count, fences;
static void record_line(uintptr_t at, bool optimized) { (void)optimized; assert(count<1024); recorded[count++]=at; }
static void record_fence(void) { ++fences; }
''' + intercepted_header() + '\nstatic void\n' + flush + '\n' + accumulator + r'''
int main(void) {
  _Alignas(64) uint8_t memory[32768];
  for(unsigned offset=0;offset<128;++offset)
    for(unsigned bytes=0;bytes<258;++bytes) {
      count=fences=0;
      ps5_flush_gpu_data_group(memory+offset,bytes,PS5_FLUSH_DESCRIPTOR);
      unsigned expected=0;
      for(unsigned line=0;line<512;line+=64)
        if(bytes && line<offset+bytes && line+64>offset)
          assert(recorded[expected++]==(uintptr_t)memory+line);
      assert(count==expected && fences==1);
    }
  // Overlapping descriptor and uniform writes on one backing share their union.
  struct ps5_descriptor_flush_range range={0};
  count=fences=0;
  ps5_descriptor_flush_record(&range,memory,0,1024,PS5_FLUSH_UNIFORM);
  ps5_descriptor_flush_record(&range,memory,768,816,PS5_FLUSH_DESCRIPTOR);
  assert(count==0 && fences==0);
  ps5_descriptor_flush_finish(&range);
  assert(count==16 && fences==1 && range.data==NULL);
  assert(recorded[0]==(uintptr_t)memory && recorded[15]==(uintptr_t)memory+960);

  // Finishing an empty range does nothing; NULL selects the immediate fallback.
  ps5_descriptor_flush_finish(&range);
  assert(fences==1);
  ps5_descriptor_flush_record(NULL,memory,63,65,PS5_FLUSH_DESCRIPTOR);
  assert(count==18 && fences==2);
  assert(recorded[16]==(uintptr_t)memory && recorded[17]==(uintptr_t)memory+64);

  // A backing-buffer change flushes the old range before tracking the new one.
  ps5_descriptor_flush_record(&range,memory,0,16,PS5_FLUSH_UNIFORM);
  ps5_descriptor_flush_record(&range,memory+512,0,16,PS5_FLUSH_DESCRIPTOR);
  assert(fences==3 && range.data==memory+512);
  ps5_descriptor_flush_finish(&range);
  assert(fences==4 && count==20);

  // Separate descriptor and payload accumulators leave the 0x1000 gap untouched.
  struct ps5_descriptor_flush_range descriptor={0}, payload={0};
  count=fences=0;
  ps5_descriptor_flush_record(&descriptor,memory,0,48,PS5_FLUSH_DESCRIPTOR);
  ps5_descriptor_flush_record(&payload,memory,0x1000,0x1040,PS5_FLUSH_UNIFORM);
  assert(count==0 && fences==0);
  ps5_descriptor_flush_finish(&descriptor);
  ps5_descriptor_flush_finish(&payload);
  assert(count==2 && fences==2);
  assert(recorded[0]==(uintptr_t)memory);
  assert(recorded[1]==(uintptr_t)memory+0x1000);
  puts("PASS: cache-line alignment and empty ranges; overlap union; immediate fallback; backing changes; separate descriptor/payload fences exclude the 0x1000 gap");
}
'''
with tempfile.TemporaryDirectory() as temp:
    c = Path(temp)/'test.c'
    c.write_text(program)
    binary=Path(temp)/'test'
    subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Wno-unused-variable','-Wno-unused-parameter',str(c),'-o',str(binary)],check=True)
    subprocess.run([str(binary)],check=True)
