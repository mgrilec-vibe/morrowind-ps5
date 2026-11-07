#ifndef OPENMW_PS5CPUSAMPLER_HPP
#define OPENMW_PS5CPUSAMPLER_HPP

#include <cstdint>
#include <filesystem>
#include <string>

namespace MWPS5Benchmark::CpuSampling
{
    void setFrameId(uint32_t frameId) noexcept;
    bool start(std::string& error);
    bool stop(std::string& error);
    bool writeSamples(const std::filesystem::path& path, std::string& error);
    bool active() noexcept;

    extern "C" void openmw_ps5_cpu_sample_anchor();
}

#endif
