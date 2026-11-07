#include "ps5cpusampler.hpp"

#include "ps5cpusampler-walker.hpp"

#include <array>
#include <atomic>
#include <cerrno>
#include <cstdlib>

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <string>

#if defined(__PROSPERO__)
#include <pthread.h>
#include <pthread_np.h>
#include <sched.h>
#include <signal.h>
#include <sys/mman.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <ucontext.h>
#include <unistd.h>
#endif

namespace MWPS5Benchmark::CpuSampling
{
    extern "C" void openmw_ps5_cpu_sample_anchor() {}

namespace
{
    constexpr uint64_t RequestedIntervalUs = 1000;
    constexpr size_t MaxRecords = 16384;
    std::array<uint64_t, MaxRecords> gRecords{};
    std::array<uint32_t, MaxRecords> gFrameIds{};
#if defined(__PROSPERO__)
    std::array<std::array<uint64_t, Detail::MaxCallerRecords>, MaxRecords> gCallerRecords{};
    std::array<uint8_t, MaxRecords> gCallerCounts{};
    std::array<uint8_t, MaxRecords> gSamplingStackMatches{};
#endif
#if defined(__PROSPERO__)
    constexpr size_t MaxModules = 32;
    constexpr size_t ModuleQueryBudget = 64;
    constexpr uint64_t ModuleCanary = UINT64_C(0x9e3779b97f4a7c15);
    constexpr int ModuleExecuteProtection = 4;

    struct ModuleSegment
    {
        uint64_t address;
        uint32_t size;
        int32_t protection;
    };

    struct ModuleInfoEx
    {
        uint64_t size;
        char name[256];
        int32_t id;
        uint32_t tlsIndex;
        uint64_t tlsInitAddress;
        uint32_t tlsInitSize;
        uint32_t tlsSize;
        uint32_t tlsOffset;
        uint32_t tlsAlign;
        uint64_t initProcAddress;
        uint64_t finiProcAddress;
        uint64_t reserved1;
        uint64_t reserved2;
        uint64_t ehFrameHeaderAddress;
        uint64_t ehFrameAddress;
        uint32_t ehFrameHeaderSize;
        uint32_t ehFrameSize;
        ModuleSegment segments[4];
        uint32_t segmentCount;
        uint32_t refCount;
    };

    struct GuardedModuleInfo
    {
        uint64_t before[4];
        ModuleInfoEx info;
        unsigned char oversizedTail[256];
        uint64_t after[4];
    };

    static_assert(sizeof(ModuleSegment) == 0x10, "unexpected PS5 module segment layout");
    static_assert(offsetof(ModuleInfoEx, name) == 0x8, "unexpected PS5 module name offset");
    static_assert(offsetof(ModuleInfoEx, id) == 0x108, "unexpected PS5 module id offset");
    static_assert(offsetof(ModuleInfoEx, segments) == 0x160, "unexpected PS5 module layout");
    static_assert(offsetof(ModuleInfoEx, segmentCount) == 0x1a0, "unexpected PS5 module layout");
    static_assert(sizeof(ModuleInfoEx) == 424, "unexpected PS5 module info size");
    static_assert(alignof(ModuleInfoEx) == 8, "unexpected PS5 module info alignment");
    static_assert(offsetof(GuardedModuleInfo, oversizedTail) == 456,
        "oversized canary must follow the probed module info size");
    static_assert(offsetof(GuardedModuleInfo, after) == 712,
        "trailing canaries must follow the oversized canary");
    static_assert(sizeof(GuardedModuleInfo) == 744, "unexpected guarded module storage size");

    extern "C" int sceKernelGetModuleInfoFromAddr(uint64_t address, int flags, ModuleInfoEx* info);

    struct ModuleSet
    {
        ModuleInfoEx modules[MaxModules]{};
        uint64_t queriedAddresses[ModuleQueryBudget]{};
        size_t count = 0;
        size_t queries = 0;
        size_t queriedAddressCount = 0;
        uint32_t errors = 0;
        bool limitReached = false;
    };

    bool moduleCanariesIntact(const GuardedModuleInfo& guarded) noexcept
    {
        for (size_t i = 0; i < 4; ++i)
        {
            if (guarded.before[i] != (ModuleCanary ^ i)
                || guarded.after[i] != (ModuleCanary ^ (i + 4)))
                return false;
        }
        for (unsigned char byte : guarded.oversizedTail)
            if (byte != 0xa5)
                return false;
        return true;
    }

    bool segmentRangeValid(const ModuleSegment& segment) noexcept
    {
        return segment.size == 0 || segment.address <= UINT64_MAX - segment.size;
    }

    bool segmentContains(const ModuleSegment& segment, uint64_t pc) noexcept
    {
        return (segment.protection & ModuleExecuteProtection) != 0 && segment.size != 0
            && pc >= segment.address && pc - segment.address < segment.size;
    }

    bool moduleCovers(const ModuleInfoEx& module, uint64_t pc) noexcept
    {
        for (uint32_t i = 0; i < module.segmentCount; ++i)
            if (segmentContains(module.segments[i], pc))
                return true;
        return false;
    }

    bool knownExecutableModuleCovers(const ModuleSet& modules, uint64_t pc) noexcept
    {
        for (size_t i = 0; i < modules.count; ++i)
            if (moduleCovers(modules.modules[i], pc))
                return true;
        return false;
    }

    void queryModuleForPc(ModuleSet& modules, uint64_t pc) noexcept
    {
        for (size_t i = 0; i < modules.queriedAddressCount; ++i)
            if (modules.queriedAddresses[i] == pc)
                return;
        if (modules.queries == ModuleQueryBudget)
        {
            modules.limitReached = true;
            return;
        }
        modules.queriedAddresses[modules.queriedAddressCount++] = pc;
        ++modules.queries;
        GuardedModuleInfo guarded{};
        for (size_t i = 0; i < 4; ++i)
        {
            guarded.before[i] = ModuleCanary ^ i;
            guarded.after[i] = ModuleCanary ^ (i + 4);
        }
        std::memset(guarded.oversizedTail, 0xa5, sizeof(guarded.oversizedTail));
        guarded.info.size = sizeof(guarded.info);
        const int result = sceKernelGetModuleInfoFromAddr(pc, 1, &guarded.info);
        bool valid = result == 0 && moduleCanariesIntact(guarded)
            && guarded.info.size <= sizeof(guarded.info)
            && guarded.info.segmentCount <= 4;
        bool queriedPcIsExecutable = false;
        if (valid)
        {
            for (uint32_t i = 0; i < guarded.info.segmentCount; ++i)
            {
                const ModuleSegment& segment = guarded.info.segments[i];
                if (!segmentRangeValid(segment))
                {
                    valid = false;
                    break;
                }
                queriedPcIsExecutable |= segmentContains(segment, pc);
            }
            valid &= queriedPcIsExecutable;
        }
        if (!valid)
        {
            ++modules.errors;
            return;
        }
        if (modules.count == MaxModules)
        {
            modules.limitReached = true;
            return;
        }
        modules.modules[modules.count++] = guarded.info;
    }

    void discoverModules(ModuleSet& modules, uint64_t recordedCount) noexcept
    {
        queryModuleForPc(modules, reinterpret_cast<uintptr_t>(&openmw_ps5_cpu_sample_anchor));
        for (uint64_t i = 0; i < recordedCount && !modules.limitReached; ++i)
        {
            const uint64_t pc = gRecords[static_cast<size_t>(i)];
            if (!knownExecutableModuleCovers(modules, pc))
                queryModuleForPc(modules, pc);
        }
    }

    struct KnownImport
    {
        const char* name;
        uintptr_t address;
    };

    void populateKnownImports(KnownImport* imports) noexcept
    {
        imports[0] = {"select", reinterpret_cast<uintptr_t>(&select)};
        imports[1] = {"send", reinterpret_cast<uintptr_t>(&send)};
        imports[2] = {"recv", reinterpret_cast<uintptr_t>(&recv)};
        imports[3] = {"clock_gettime", reinterpret_cast<uintptr_t>(&clock_gettime)};
        imports[4] = {"gettimeofday", reinterpret_cast<uintptr_t>(&gettimeofday)};
        imports[5] = {"nanosleep", reinterpret_cast<uintptr_t>(&nanosleep)};
        imports[6] = {"sched_yield", reinterpret_cast<uintptr_t>(&sched_yield)};
        imports[7] = {"read", reinterpret_cast<uintptr_t>(&read)};
        imports[8] = {"write", reinterpret_cast<uintptr_t>(&write)};
        imports[9] = {"mmap", reinterpret_cast<uintptr_t>(&mmap)};
        imports[10] = {"munmap", reinterpret_cast<uintptr_t>(&munmap)};
        imports[11] = {"mprotect", reinterpret_cast<uintptr_t>(&mprotect)};
        imports[12] = {"pthread_mutex_lock", reinterpret_cast<uintptr_t>(&pthread_mutex_lock)};
        imports[13] = {"pthread_mutex_unlock", reinterpret_cast<uintptr_t>(&pthread_mutex_unlock)};
        imports[14] = {"pthread_cond_wait", reinterpret_cast<uintptr_t>(&pthread_cond_wait)};
        imports[15] = {"pthread_cond_timedwait", reinterpret_cast<uintptr_t>(&pthread_cond_timedwait)};
        imports[16] = {"pthread_self", reinterpret_cast<uintptr_t>(&pthread_self)};
        imports[17] = {"pthread_getspecific", reinterpret_cast<uintptr_t>(&pthread_getspecific)};
        imports[18] = {"pthread_setspecific", reinterpret_cast<uintptr_t>(&pthread_setspecific)};
        imports[19] = {"memcpy", reinterpret_cast<uintptr_t>(&std::memcpy)};
        imports[20] = {"memset", reinterpret_cast<uintptr_t>(&std::memset)};
        imports[21] = {"malloc", reinterpret_cast<uintptr_t>(&std::malloc)};
        imports[22] = {"free", reinterpret_cast<uintptr_t>(&std::free)};
    }
#endif

#if defined(__PROSPERO__)
    // PS5 prefix: https://raw.githubusercontent.com/mihawk-99/PS5_PayloadSDK/master/
    // platform/include/ps5platform/context.h; see platform/docs/PROBE.md and the
    // console probe confirming RIP at base+0xe0 (cpu-sampling-context-probe-result.json).
    struct Ps5SignalContextPrefix
    {
        sigset_t uc_sigmask;
        unsigned char platformReserved[48];
        mcontext_t uc_mcontext;
    };
    static_assert(offsetof(Ps5SignalContextPrefix, uc_mcontext) == 64,
        "unexpected PS5 signal-context prefix layout");
    static_assert(offsetof(Ps5SignalContextPrefix, uc_mcontext) + offsetof(mcontext_t, mc_rip) == 0xe0,
        "unexpected PS5 RIP offset");
    static_assert(offsetof(Ps5SignalContextPrefix, uc_mcontext) + offsetof(mcontext_t, mc_rbp) == 0x88,
        "unexpected PS5 RBP offset");
    static_assert(offsetof(Ps5SignalContextPrefix, uc_mcontext) + offsetof(mcontext_t, mc_rsp) == 0xf8,
        "unexpected PS5 RSP offset");
#endif

    static_assert(std::atomic<uint64_t>::is_always_lock_free,
        "CPU sampling requires lock-free 64-bit atomics");
    static_assert(std::atomic<uint32_t>::is_always_lock_free,
        "CPU sampling requires lock-free 32-bit atomics");

    std::atomic<uint64_t> gSampleCount{0};
    std::atomic<uint64_t> gRecordedCount{0};
    std::atomic<uint64_t> gDroppedCount{0};
    std::atomic<uint64_t> gInvalidContextCount{0};
    std::atomic<uint32_t> gHandlersInFlight{0};
    std::atomic<uint32_t> gActive{0};
    std::atomic<uint32_t> gCurrentFrameId{0};

    bool gHandlerInstalled = false;
    bool gStopped = false;
#if defined(__PROSPERO__)
    bool gMaskSaved = false;
    sigset_t gPreviousMask{};
    pthread_t gSamplingThread{};
    Detail::StackBounds gSamplingStackBounds{};
    bool gSamplingStackBoundsAvailable = false;
    const char* gSamplingStackBoundsError = "not_initialized";
#endif

    using Detail::validPc;

#if defined(__PROSPERO__)
    bool discoverSamplingStackBounds() noexcept
    {
        gSamplingStackBoundsAvailable = false;
        gSamplingStackBoundsError = "pthread_attr_init_failed";
        pthread_attr_t attributes{};
        if (pthread_attr_init(&attributes) != 0)
            return false;

        gSamplingStackBoundsError = "pthread_attr_get_np_failed";
        bool ok = pthread_attr_get_np(pthread_self(), &attributes) == 0;
        void* stackBase = nullptr;
        size_t stackSize = 0;
        if (ok)
        {
            gSamplingStackBoundsError = "pthread_attr_getstack_failed";
            ok = pthread_attr_getstack(&attributes, &stackBase, &stackSize) == 0;
        }
        const int destroyResult = pthread_attr_destroy(&attributes);
        if (ok && destroyResult != 0)
        {
            gSamplingStackBoundsError = "pthread_attr_destroy_failed";
            ok = false;
        }
        if (!ok)
            return false;

        const uintptr_t low = reinterpret_cast<uintptr_t>(stackBase);
        if (stackBase == nullptr || stackSize == 0 || low > UINTPTR_MAX - stackSize)
        {
            gSamplingStackBoundsError = "invalid_stack_bounds";
            return false;
        }
        const uintptr_t high = low + stackSize;
        uintptr_t localAddress = 0;
        const uintptr_t local = reinterpret_cast<uintptr_t>(&localAddress);
        if (local < low || local >= high)
        {
            gSamplingStackBoundsError = "current_thread_outside_stack_bounds";
            return false;
        }
        gSamplingStackBounds = {low, high};
        gSamplingStackBoundsError = nullptr;
        gSamplingStackBoundsAvailable = true;
        return true;
    }
#endif

#if defined(__PROSPERO__)
    void sampleSignalHandler(int, siginfo_t*, void* context) noexcept
    {
        gHandlersInFlight.fetch_add(1, std::memory_order_seq_cst);
        if (gActive.load(std::memory_order_seq_cst))
        {
            if (context == nullptr)
            {
                gInvalidContextCount.fetch_add(1, std::memory_order_relaxed);
            }
            else
            {
                const auto* prefix = static_cast<const Ps5SignalContextPrefix*>(context);
                const uint64_t pc = static_cast<uint64_t>(prefix->uc_mcontext.mc_rip);
                if (!validPc(pc))
                    gInvalidContextCount.fetch_add(1, std::memory_order_relaxed);
                else
                {
                    const uint64_t index = gSampleCount.fetch_add(1, std::memory_order_relaxed);
                    if (index < MaxRecords)
                    {
                        const size_t recordIndex = static_cast<size_t>(index);
                        gRecords[recordIndex] = pc;
                        gFrameIds[recordIndex] = gCurrentFrameId.load(std::memory_order_relaxed);
                        uint8_t candidateCount = 0;
                        const uintptr_t rsp = static_cast<uintptr_t>(prefix->uc_mcontext.mc_rsp);
                        const uintptr_t rbp = static_cast<uintptr_t>(prefix->uc_mcontext.mc_rbp);
                        const bool stackMatches = gSamplingStackBoundsAvailable
                            && Detail::stackContainsRsp(rsp, gSamplingStackBounds);
                        if (stackMatches)
                            candidateCount = static_cast<uint8_t>(Detail::walkFramePointerCandidates(
                                rsp, rbp, gSamplingStackBounds, gCallerRecords[recordIndex].data()));
                        gCallerCounts[recordIndex] = candidateCount;
                        gSamplingStackMatches[recordIndex] = stackMatches ? 1 : 0;
                        gRecordedCount.fetch_add(1, std::memory_order_relaxed);
                    }
                    else
                        gDroppedCount.fetch_add(1, std::memory_order_relaxed);
                }
            }
        }
        gHandlersInFlight.fetch_sub(1, std::memory_order_seq_cst);
    }

    bool timerIsArmed(const itimerval& timer) noexcept
    {
        return timer.it_interval.tv_sec != 0 || timer.it_interval.tv_usec != 0
            || timer.it_value.tv_sec != 0 || timer.it_value.tv_usec != 0;
    }

    bool ownsSignalHandler() noexcept
    {
        struct sigaction current{};
        if (sigaction(SIGPROF, nullptr, &current) != 0)
            return false;
        return (current.sa_flags & SA_SIGINFO) != 0 && current.sa_sigaction == sampleSignalHandler;
    }

    int restoreSavedMask() noexcept
    {
        if (!gMaskSaved)
            return 0;
        const int result = pthread_sigmask(SIG_SETMASK, &gPreviousMask, nullptr);
        if (result == 0)
            gMaskSaved = false;
        return result;
    }
#endif
}

void setFrameId(uint32_t frameId) noexcept
{
    gCurrentFrameId.store(frameId, std::memory_order_relaxed);
}


bool active() noexcept
{
    return gActive.load(std::memory_order_acquire);
}

bool start(std::string& error)
{
    error.clear();
#if !defined(__PROSPERO__)
    error = "unsupported_platform: SIGPROF/ITIMER_PROF sampling requires PS5";
    return false;
#else
    if (gMaskSaved)
    {
        error = "previous_signal_mask_not_restored";
        return false;
    }
    gStopped = false;
    if (gActive.load(std::memory_order_seq_cst))
    {
        error = "already_active";
        return false;
    }

    struct sigaction current{};
    if (sigaction(SIGPROF, nullptr, &current) != 0)
    {
        error = std::string("sigaction_query_failed: ") + std::strerror(errno);
        return false;
    }
    if (gHandlerInstalled)
    {
        if (!ownsSignalHandler())
        {
            error = "sigprof_handler_ownership_lost";
            return false;
        }
    }
    else if (current.sa_handler != SIG_DFL)
    {
        error = "sigprof_handler_already_in_use";
        return false;
    }

    itimerval existingTimer{};
    if (getitimer(ITIMER_PROF, &existingTimer) != 0)
    {
        error = std::string("getitimer_failed: ") + std::strerror(errno);
        return false;
    }
    if (timerIsArmed(existingTimer))
    {
        error = "itimer_prof_already_in_use";
        return false;
    }

    sigset_t profSet{};
    sigemptyset(&profSet);
    sigaddset(&profSet, SIGPROF);
    const int maskError = pthread_sigmask(SIG_BLOCK, &profSet, &gPreviousMask);
    if (maskError != 0)
    {
        error = std::string("pthread_sigmask_block_failed: ") + std::strerror(maskError);
        return false;
    }
    gMaskSaved = true;
    gSamplingThread = pthread_self();
    discoverSamplingStackBounds();

    if (!gHandlerInstalled)
    {
        struct sigaction action{};
        sigemptyset(&action.sa_mask);
        action.sa_sigaction = sampleSignalHandler;
        action.sa_flags = SA_SIGINFO | SA_RESTART;
        if (sigaction(SIGPROF, &action, nullptr) != 0)
        {
            const int savedErrno = errno;
            const int maskRestoreError = restoreSavedMask();
            error = std::string("sigaction_install_failed: ") + std::strerror(savedErrno);
            if (maskRestoreError != 0)
                error += std::string("; pthread_sigmask_restore_failed: ") + std::strerror(maskRestoreError);
            return false;
        }
        gHandlerInstalled = true;
    }
    else if (!ownsSignalHandler())
    {
        const int maskRestoreError = restoreSavedMask();
        error = "sigprof_handler_ownership_lost";
        if (maskRestoreError != 0)
            error += std::string("; pthread_sigmask_restore_failed: ") + std::strerror(maskRestoreError);
        return false;
    }

    gCurrentFrameId.store(0, std::memory_order_relaxed);
    gSampleCount.store(0, std::memory_order_relaxed);
    gRecordedCount.store(0, std::memory_order_relaxed);
    gDroppedCount.store(0, std::memory_order_relaxed);
    // Each record overwrites its live caller prefix before publishing its count.
    gCallerCounts.fill(0);
    gSamplingStackMatches.fill(0);
    gInvalidContextCount.store(0, std::memory_order_relaxed);

    itimerval timer{};
    timer.it_interval.tv_sec = 0;
    timer.it_interval.tv_usec = static_cast<suseconds_t>(RequestedIntervalUs);
    timer.it_value = timer.it_interval;
    if (setitimer(ITIMER_PROF, &timer, nullptr) != 0)
    {
        const int savedErrno = errno;
        const int maskRestoreError = restoreSavedMask();
        error = std::string("setitimer_arm_failed: ") + std::strerror(savedErrno);
        if (maskRestoreError != 0)
            error += std::string("; pthread_sigmask_restore_failed: ") + std::strerror(maskRestoreError);
        return false;
    }

    gActive.store(true, std::memory_order_seq_cst);
    const int unblockError = pthread_sigmask(SIG_UNBLOCK, &profSet, nullptr);
    if (unblockError != 0)
    {
        gActive.store(false, std::memory_order_seq_cst);
        itimerval disabled{};
        const int timerError = setitimer(ITIMER_PROF, &disabled, nullptr) == 0 ? 0 : errno;
        const int maskRestoreError = restoreSavedMask();
        error = std::string("pthread_sigmask_unblock_failed: ") + std::strerror(unblockError);
        if (timerError != 0)
            error += std::string("; setitimer_disarm_failed: ") + std::strerror(timerError);
        if (maskRestoreError != 0)
            error += std::string("; pthread_sigmask_restore_failed: ") + std::strerror(maskRestoreError);
        return false;
    }
    return true;
#endif
}

bool stop(std::string& error)
{
    error.clear();
#if !defined(__PROSPERO__)
    error = "unsupported_platform: SIGPROF/ITIMER_PROF sampling requires PS5";
    return false;
#else
    if (!gActive.load(std::memory_order_seq_cst))
    {
        if (!gMaskSaved)
        {
            error = "not_active";
            return false;
        }
        if (pthread_equal(gSamplingThread, pthread_self()) == 0)
        {
            error = "stop_must_run_on_start_thread";
            return false;
        }
        const int restoreError = restoreSavedMask();
        if (restoreError != 0)
        {
            error = std::string("pthread_sigmask_restore_failed: ") + std::strerror(restoreError);
            return false;
        }
        return true;
    }
    if (!gMaskSaved || pthread_equal(gSamplingThread, pthread_self()) == 0)
    {
        error = "stop_must_run_on_start_thread";
        return false;
    }

    gActive.store(false, std::memory_order_seq_cst);
    bool ok = true;
    if (!ownsSignalHandler())
    {
        error = "sigprof_handler_ownership_lost";
        ok = false;
    }
    else
    {
        itimerval disabled{};
        if (setitimer(ITIMER_PROF, &disabled, nullptr) != 0)
        {
            error = std::string("setitimer_disarm_failed: ") + std::strerror(errno);
            ok = false;
        }
    }
    while (gHandlersInFlight.load(std::memory_order_seq_cst) != 0) {}
    gCurrentFrameId.store(0, std::memory_order_relaxed);
    const int restoreError = restoreSavedMask();
    if (restoreError != 0)
    {
        if (!error.empty()) error += "; ";
        error += std::string("pthread_sigmask_restore_failed: ") + std::strerror(restoreError);
        ok = false;
    }
    gStopped = true;
    return ok;
#endif
}

bool writeSamples(const std::filesystem::path& path, std::string& error)
{
    error.clear();
    if (gActive.load(std::memory_order_seq_cst))
    {
        error = "sampling_active: stop sampling before writing";
        return false;
    }
#if !defined(__PROSPERO__)
    error = "unsupported_platform: SIGPROF/ITIMER_PROF sampling requires PS5";
    return false;
#else
    if (!gStopped)
    {
        error = "sampling_not_stopped";
        return false;
    }
    if (!gHandlerInstalled)
    {
        error = "sampling_not_stopped";
        return false;
    }
#endif
    const uint64_t sampleCount = gSampleCount.load(std::memory_order_acquire);
    const uint64_t recordedCount = gRecordedCount.load(std::memory_order_acquire);
    const uint64_t droppedCount = gDroppedCount.load(std::memory_order_acquire);
    const uint64_t invalidCount = gInvalidContextCount.load(std::memory_order_acquire);
    if (sampleCount != recordedCount + droppedCount)
    {
        error = "sample_count_invariant_failed";
        return false;
    }
#if defined(__PROSPERO__)
    // Module queries are deliberately post-capture: the handler records PCs only.
    ModuleSet moduleSet{};
    discoverModules(moduleSet, recordedCount);
#endif

    std::ofstream output(path, std::ios::binary | std::ios::trunc);
    if (!output)
    {
        error = "sample_output_open_failed: " + path.string();
        return false;
    }
    output << "{\"version\":1,\"method\":\"SIGPROF/ITIMER_PROF\",\"requested_interval_us\":"
           << RequestedIntervalUs << ",\"anchor_symbol\":\"openmw_ps5_cpu_sample_anchor\",\"anchor_address\":\"0x"
           << std::hex << reinterpret_cast<uintptr_t>(&openmw_ps5_cpu_sample_anchor) << std::dec
           << "\",\"sample_count\":" << sampleCount << ",\"recorded_count\":" << recordedCount
           << ",\"dropped_count\":" << droppedCount << ",\"invalid_context_count\":" << invalidCount;
#if defined(__PROSPERO__)
    output << ",\"stack_bounds_available\":"
           << (gSamplingStackBoundsAvailable ? "true" : "false");
    if (!gSamplingStackBoundsAvailable)
        output << ",\"stack_bounds_error\":\"" << gSamplingStackBoundsError << '"';
#endif
    output << ",\"pc_records\":[";
    for (uint64_t i = 0; i < recordedCount; ++i)
    {
        if (i != 0) output << ',';
        output << "\"0x" << std::hex << gRecords[static_cast<size_t>(i)] << std::dec << '"';
    }
    output << ']';
    output << ",\"frame_ids\":[";
    for (uint64_t i = 0; i < recordedCount; ++i)
    {
        if (i != 0) output << ',';
        output << gFrameIds[static_cast<size_t>(i)];
    }
    output << ']';
#if defined(__PROSPERO__)
    output << ",\"caller_records\":[";
    for (uint64_t i = 0; i < recordedCount; ++i)
    {
        if (i != 0) output << ',';
        output << '[';
        const size_t recordIndex = static_cast<size_t>(i);
        for (uint8_t callerIndex = 0; callerIndex < gCallerCounts[recordIndex]; ++callerIndex)
        {
            if (callerIndex != 0) output << ',';
            output << "\"0x" << std::hex
                   << gCallerRecords[recordIndex][callerIndex] << std::dec << '"';
        }
        output << ']';
    }
    output << "],\"sampling_stack_matches\":[";
    for (uint64_t i = 0; i < recordedCount; ++i)
    {
        if (i != 0) output << ',';
        output << (gSamplingStackMatches[static_cast<size_t>(i)] ? "true" : "false");
    }
    output << ']';
    output << ",\"modules\":[";
    for (size_t moduleIndex = 0; moduleIndex < moduleSet.count; ++moduleIndex)
    {
        if (moduleIndex != 0)
            output << ',';
        const ModuleInfoEx& module = moduleSet.modules[moduleIndex];
        output << "{\"name\":\"";
        for (size_t nameIndex = 0; nameIndex < sizeof(module.name) && module.name[nameIndex] != '\0'; ++nameIndex)
        {
            const unsigned char character = static_cast<unsigned char>(module.name[nameIndex]);
            if (character == '"' || character == '\\')
                output << '\\' << static_cast<char>(character);
            else if (character == '\b')
                output << "\\b";
            else if (character == '\f')
                output << "\\f";
            else if (character == '\n')
                output << "\\n";
            else if (character == '\r')
                output << "\\r";
            else if (character == '\t')
                output << "\\t";
            else if (character < 0x20)
                output << "\\u00" << std::hex << static_cast<unsigned>(character >> 4)
                       << static_cast<unsigned>(character & 0xf) << std::dec;
            else
                output << static_cast<char>(character);
        }
        output << "\",\"id\":" << module.id << ",\"segments\":[";
        for (uint32_t segmentIndex = 0; segmentIndex < module.segmentCount; ++segmentIndex)
        {
            if (segmentIndex != 0)
                output << ',';
            const ModuleSegment& segment = module.segments[segmentIndex];
            output << "{\"address\":\"0x" << std::hex << segment.address << std::dec
                   << "\",\"size\":" << segment.size << ",\"protection\":" << segment.protection << '}';
        }
        output << "]}";
    }
    output << "],\"module_query_errors\":" << moduleSet.errors
           << ",\"module_query_limit_reached\":" << (moduleSet.limitReached ? "true" : "false")
           << ",\"known_imports\":[";
    KnownImport imports[23]{};
    populateKnownImports(imports);
    constexpr size_t importCount = sizeof(imports) / sizeof(imports[0]);
    for (size_t i = 0; i < importCount; ++i)
    {
        if (i != 0)
            output << ',';
        output << "{\"name\":\"" << imports[i].name << "\",\"address\":\"0x"
               << std::hex << imports[i].address << std::dec << "\"}";
    }
    output << ']';
#endif
    output << "}\n";
    output.flush();
    if (!output)
    {
        error = "sample_output_write_failed: " + path.string();
        return false;
    }
    output.close();
    if (output.fail())
    {
        error = "sample_output_close_failed: " + path.string();
        return false;
    }
    return true;
}
}
