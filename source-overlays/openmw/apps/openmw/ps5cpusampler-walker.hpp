#ifndef OPENMW_PS5CPUSAMPLER_WALKER_HPP
#define OPENMW_PS5CPUSAMPLER_WALKER_HPP

#include <cstddef>
#include <cstdint>

namespace MWPS5Benchmark::CpuSampling::Detail
{
    constexpr size_t MaxCallerRecords = 8;

    struct StackBounds
    {
        uintptr_t low;
        uintptr_t high;
    };

    inline bool validPc(uint64_t pc) noexcept
    {
        return pc >= 0x10000 && (pc >> 47 == 0 || pc >> 47 == 0x1ffff);
    }

    inline bool stackContainsRsp(uintptr_t rsp, StackBounds bounds) noexcept
    {
        return bounds.low < bounds.high && rsp >= bounds.low && rsp < bounds.high;
    }

    inline size_t walkFramePointerCandidates(uintptr_t rsp, uintptr_t rbp, StackBounds bounds,
        uint64_t* candidates) noexcept
    {
        constexpr uintptr_t FrameSize = 2 * sizeof(uintptr_t);
        size_t count = 0;
        if (candidates == nullptr || !stackContainsRsp(rsp, bounds))
            return count;

        while (count < MaxCallerRecords)
        {
            if (rbp < rsp || rbp % alignof(uintptr_t) != 0 || rbp < bounds.low
                || bounds.high - bounds.low < FrameSize || rbp > bounds.high - FrameSize)
                break;

            const auto* frame = reinterpret_cast<const uintptr_t*>(rbp);
            const uintptr_t nextFrame = frame[0];
            const uint64_t returnPc = static_cast<uint64_t>(frame[1]);
            if (!validPc(returnPc))
                break;
            candidates[count++] = returnPc;
            if (nextFrame <= rbp)
                break;
            rbp = nextFrame;
        }
        return count;
    }
}

#endif
