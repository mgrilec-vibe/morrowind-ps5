#include "ps5cpusampler-walker.hpp"

#include <array>
#include <cassert>
#include <cstdint>

using MWPS5Benchmark::CpuSampling::Detail::MaxCallerRecords;
using MWPS5Benchmark::CpuSampling::Detail::StackBounds;
using MWPS5Benchmark::CpuSampling::Detail::walkFramePointerCandidates;

int main()
{
    alignas(uintptr_t) std::array<std::array<uintptr_t, 2>, 10> frames{};
    const uintptr_t low = reinterpret_cast<uintptr_t>(frames.data());
    const uintptr_t high = low + sizeof(frames);
    const StackBounds bounds{low, high};
    std::array<uint64_t, MaxCallerRecords> callers{};

    frames[0] = {reinterpret_cast<uintptr_t>(frames[1].data()), 0x401020};
    frames[1] = {reinterpret_cast<uintptr_t>(frames[2].data()), 0x402030};
    frames[2] = {0, 0x403040};
    assert(walkFramePointerCandidates(low, low, bounds, callers.data()) == 3);
    assert(callers[0] == 0x401020 && callers[1] == 0x402030 && callers[2] == 0x403040);

    assert(walkFramePointerCandidates(low, high, bounds, callers.data()) == 0);
    assert(walkFramePointerCandidates(high, low, bounds, callers.data()) == 0);
    assert(walkFramePointerCandidates(low, low + 1, bounds, callers.data()) == 0);

    frames[0] = {low, 0x401020};
    assert(walkFramePointerCandidates(low, low, bounds, callers.data()) == 1);

    for (size_t index = 0; index < frames.size(); ++index)
    {
        frames[index][0] = index + 1 < frames.size()
            ? reinterpret_cast<uintptr_t>(frames[index + 1].data()) : 0;
        frames[index][1] = 0x410000 + index * 16;
    }
    assert(walkFramePointerCandidates(low, low, bounds, callers.data()) == MaxCallerRecords);
    assert(callers[MaxCallerRecords - 1] == 0x410070);
    return 0;
}
