#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <tlhelp32.h>
#include <bcrypt.h>
#include <fcntl.h>
#include <io.h>
#include <algorithm>
#include <array>
#include <cstdint>
#include <cstring>
#include <cwctype>
#include <iomanip>
#include <iostream>
#include <limits>
#include <locale>
#include <functional>
#include <chrono>
#include <atomic>
#include <thread>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>
#include <unordered_map>
#include <unordered_set>
#include <string_view>
#include <deque>
#include <memory>
#include <mutex>
#include <utility>

#pragma comment(lib, "bcrypt.lib")
static_assert(sizeof(void*) == 8, "Build the collector for Windows x64.");

namespace {
struct TimedStat { uint64_t calls = 0, nanoseconds = 0; };
struct Metrics {
    bool enabled = false;
    TimedStat hash, query, rpm, alive, identity;
    uint64_t bytesRead = 0;
} metrics;
struct Measure {
    TimedStat& stat;
    std::chrono::steady_clock::time_point began{};
    explicit Measure(TimedStat& target) : stat(target) {
        if (metrics.enabled) began = std::chrono::steady_clock::now();
    }
    ~Measure() {
        if (metrics.enabled) {
            ++stat.calls;
            stat.nanoseconds += static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now() - began).count());
        }
    }
};
struct Handle {
    HANDLE value = INVALID_HANDLE_VALUE;
    explicit Handle(HANDLE h) : value(h) {}
    ~Handle() { if (value && value != INVALID_HANDLE_VALUE) CloseHandle(value); }
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
    operator HANDLE() const { return value; }
};
struct Error : std::runtime_error {
    DWORD win32;
    std::string diagnostic;
    bool anchorMismatch = false;
    uint64_t anchorSlot = 0, expectedAnchor = 0, observedAnchor = 0;
    explicit Error(const std::string& reason, DWORD code = 0, std::string detail = {})
        : std::runtime_error(reason), win32(code), diagnostic(std::move(detail)) {}
    std::string diagnosticField() const {
        return diagnostic.empty() ? "" : ",\"diagnostic\":" + diagnostic;
    }
    static Error changedAnchor(uint64_t slot, uint64_t expected, uint64_t observed) {
        Error error("packet_anchor_changed_at_end");
        error.anchorMismatch = true; error.anchorSlot = slot;
        error.expectedAnchor = expected; error.observedAnchor = observed;
        return error;
    }
};
void require(bool ok, const char* reason) { if (!ok) throw Error(reason, GetLastError()); }
std::string utf8(const std::wstring& value) {
    if (value.empty()) return {};
    int length = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), nullptr, 0, nullptr, nullptr);
    require(length > 0, "utf8_conversion_failed");
    std::string result(static_cast<size_t>(length), '\0');
    require(WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, value.data(), static_cast<int>(value.size()), result.data(), length, nullptr, nullptr) == length, "utf8_conversion_failed");
    return result;
}
// Classic-locale fast formatting; unusual/custom numeric locales retain the
// original stream formatter. No protocol/flush/read/clock behavior changes.
std::string quoteStream(const std::string& value, const std::locale& locale) {
    std::ostringstream out;
    out.imbue(locale);
    out << '\"';
    for (unsigned char c : value) {
        if (c == '\"' || c == '\\') out << '\\' << c;
        else if (c < 32) out << "\\u" << std::hex << std::setw(4) << std::setfill('0') << static_cast<unsigned>(c);
        else out << c;
    }
    out << '\"';
    return out.str();
}
std::string quote(const std::string& value) {
    const std::locale locale;
    if (locale != std::locale::classic()) return quoteStream(value, locale);
    static constexpr char digits[] = "0123456789abcdef";
    std::string out;
    if (out.max_size() < 2 || value.size() > out.max_size() - 2) return quoteStream(value, locale);
    out.reserve(value.size() + 2);
    out.push_back('\"');
    for (unsigned char c : value) {
        if (c == '\"' || c == '\\') {
            out.push_back('\\');
            out.push_back(static_cast<char>(c));
        } else if (c < 32) {
            out.append("\\u00");
            out.push_back(digits[c >> 4]);
            out.push_back(digits[c & 15]);
        } else out.push_back(static_cast<char>(c));
    }
    out.push_back('\"');
    return out;
}
std::string hex(uint64_t value) { std::ostringstream s; s << "0x" << std::hex << value; return s.str(); }
std::string bytesHexStream(const std::vector<unsigned char>& value, const std::locale& locale) {
    std::ostringstream s;
    s.imbue(locale);
    for (auto byte : value) s << std::hex << std::setw(2) << std::setfill('0') << static_cast<unsigned>(byte);
    return s.str();
}
std::string bytesHex(const std::vector<unsigned char>& value) {
    const std::locale locale;
    if (locale != std::locale::classic()) return bytesHexStream(value, locale);
    static constexpr char digits[] = "0123456789abcdef";
    std::string out;
    if (value.size() > out.max_size() / 2) return bytesHexStream(value, locale);
    out.resize(value.size() * 2);
    size_t offset = 0;
    for (auto byte : value) {
        out[offset++] = digits[byte >> 4];
        out[offset++] = digits[byte & 15];
    }
    return out;
}
std::string failureRange(const char* stage, const char* target, uint64_t address, uint64_t size) {
    return "{\"stage\":" + quote(stage) + ",\"target\":" + quote(target)
        + ",\"address\":" + quote(hex(address)) + ",\"size\":" + std::to_string(size);
}
uint64_t qpcFrequency() {
    static const uint64_t freq = []() -> uint64_t {
        LARGE_INTEGER li{};
        require(QueryPerformanceFrequency(&li) != 0 && li.QuadPart > 0, "qpc_frequency_failed");
        return static_cast<uint64_t>(li.QuadPart);
    }();
    return freq;
}
uint64_t qpcNowNs() {
    LARGE_INTEGER li{};
    require(QueryPerformanceCounter(&li) != 0 && li.QuadPart >= 0, "qpc_counter_failed");
    const uint64_t qpc = static_cast<uint64_t>(li.QuadPart);
    const uint64_t freq = qpcFrequency();
    const uint64_t sec = qpc / freq;
    const uint64_t rem = qpc % freq;
    const uint64_t remNs = rem <= std::numeric_limits<uint64_t>::max() / 1000000000ULL
        ? (rem * 1000000000ULL) / freq
        : static_cast<uint64_t>((static_cast<double>(rem) * 1000000000.0) / static_cast<double>(freq));
    return sec * 1000000000ULL + remNs;
}
Error differentReads(const char* target, uint64_t address, const std::vector<unsigned char>& first,
                     const std::vector<unsigned char>& second, bool includeExcerpt = true) {
    // Both successful reads have the same requested size. Retain only the
    // short window around the first difference, without another target read.
    const auto difference = static_cast<size_t>(std::mismatch(first.begin(), first.end(), second.begin()).first - first.begin());
    auto diagnostic = failureRange("double_read", target, address, first.size())
        + ",\"first_difference_offset\":" + std::to_string(difference);
    if (includeExcerpt) {
        const size_t offset = difference < 8 ? 0 : difference - 8;
        const size_t length = std::min<size_t>(16, first.size() - offset);
        diagnostic += ",\"excerpt_offset\":" + std::to_string(offset)
            + ",\"first_hex\":" + quote(bytesHex({first.begin() + offset, first.begin() + offset + length}))
            + ",\"second_hex\":" + quote(bytesHex({second.begin() + offset, second.begin() + offset + length}));
    }
    return Error("unstable_double_read", 0, diagnostic + "}");
}
std::string now() {
    SYSTEMTIME s{}; GetSystemTime(&s);
    char result[40]{};
    sprintf_s(result, "%04u-%02u-%02uT%02u:%02u:%02u.%03uZ", s.wYear, s.wMonth, s.wDay, s.wHour, s.wMinute, s.wSecond, s.wMilliseconds);
    return result;
}
void emit(const char* kind, const std::string& payload, bool flush = true) {
    std::cout << "{\"schema\":1,\"source\":\"native\",\"kind\":" << quote(kind)
              << ",\"observed_at\":" << quote(now())
              << ",\"qpc_ns\":" << qpcNowNs()
              << ",\"payload\":" << payload << "}\n";
    if (flush) std::cout.flush();
}
std::string fastHex(uint64_t value) {
    static constexpr char digits[] = "0123456789abcdef";
    char buffer[20];
    char* ptr = buffer + sizeof(buffer);
    do {
        *--ptr = digits[value & 15];
        value >>= 4;
    } while (value != 0);
    *--ptr = 'x';
    *--ptr = '0';
    return std::string(ptr, buffer + sizeof(buffer));
}
std::string fastBytesHex(const std::vector<unsigned char>& value) {
    static constexpr char digits[] = "0123456789abcdef";
    std::string out;
    out.resize(value.size() * 2);
    size_t offset = 0;
    for (unsigned char byte : value) {
        out[offset++] = digits[byte >> 4];
        out[offset++] = digits[byte & 15];
    }
    return out;
}
void appendNowIso(std::string& out) {
    SYSTEMTIME s{}; GetSystemTime(&s);
    char result[40]{};
    const int n = sprintf_s(result, "%04u-%02u-%02uT%02u:%02u:%02u.%03uZ", s.wYear, s.wMonth, s.wDay, s.wHour, s.wMinute, s.wSecond, s.wMilliseconds);
    if (n > 0) out.append(result, static_cast<size_t>(n));
}
void appendHexU64(std::string& out, uint64_t value) {
    static constexpr char digits[] = "0123456789abcdef";
    char buffer[20];
    char* ptr = buffer + sizeof(buffer);
    do {
        *--ptr = digits[value & 15];
        value >>= 4;
    } while (value != 0);
    *--ptr = 'x';
    *--ptr = '0';
    out.append(ptr, static_cast<size_t>((buffer + sizeof(buffer)) - ptr));
}
void appendBytesHex(std::string& out, const unsigned char* data, size_t size) {
    static constexpr char digits[] = "0123456789abcdef";
    const size_t base = out.size();
    out.resize(base + size * 2);
    char* dst = out.data() + base;
    for (size_t i = 0; i < size; ++i) {
        const unsigned char byte = data[i];
        dst[i * 2] = digits[byte >> 4];
        dst[i * 2 + 1] = digits[byte & 15];
    }
}
void emitFastLine(std::string& emitBuf, const char* kind, const std::string& payload, bool flush) {
    emitBuf.clear();
    emitBuf += "{\"schema\":1,\"source\":\"native\",\"kind\":\"";
    emitBuf += kind;
    emitBuf += "\",\"observed_at\":\"";
    appendNowIso(emitBuf);
    emitBuf += "\",\"qpc_ns\":";
    emitBuf += std::to_string(qpcNowNs());
    emitBuf += ",\"payload\":";
    emitBuf += payload;
    emitBuf += "}\n";
    std::cout.write(emitBuf.data(), static_cast<std::streamsize>(emitBuf.size()));
    if (flush) std::cout.flush();
}
uint64_t parseU64Ascii(std::string_view text) {
    if (text.empty() || text.front() == '-' || text.front() == '+') throw Error("invalid_unsigned_integer");
    const bool isHex = text.size() > 2 && text[0] == '0' && (text[1] == 'x' || text[1] == 'X');
    if (isHex) {
        text.remove_prefix(2);
        if (text.empty()) throw Error("invalid_unsigned_integer");
        uint64_t result = 0;
        for (unsigned char c : text) {
            uint64_t digit = 0;
            if (c >= '0' && c <= '9') digit = c - '0';
            else if (c >= 'a' && c <= 'f') digit = 10 + (c - 'a');
            else if (c >= 'A' && c <= 'F') digit = 10 + (c - 'A');
            else throw Error("invalid_unsigned_integer");
            if (result > (std::numeric_limits<uint64_t>::max() >> 4)) throw Error("invalid_unsigned_integer");
            result = (result << 4) | digit;
        }
        return result;
    }
    uint64_t result = 0;
    for (unsigned char c : text) {
        if (c < '0' || c > '9') throw Error("invalid_unsigned_integer");
        const uint64_t digit = c - '0';
        if (result > (std::numeric_limits<uint64_t>::max() - digit) / 10) throw Error("invalid_unsigned_integer");
        result = result * 10 + digit;
    }
    return result;
}
bool nextAsciiToken(std::string_view& rest, std::string_view& token) {
    size_t start = 0;
    while (start < rest.size() && (rest[start] == ' ' || rest[start] == '\t' || rest[start] == '\r'
            || rest[start] == '\n' || rest[start] == '\v' || rest[start] == '\f')) {
        ++start;
    }
    if (start == rest.size()) {
        rest = {};
        return false;
    }
    size_t end = start;
    while (end < rest.size() && rest[end] != ' ' && rest[end] != '\t' && rest[end] != '\r'
            && rest[end] != '\n' && rest[end] != '\v' && rest[end] != '\f') {
        ++end;
    }
    token = rest.substr(start, end - start);
    rest.remove_prefix(end);
    return true;
}
uint64_t number(const std::wstring& text) {
    if (text.empty() || text.front() == L'-' || text.front() == L'+') throw Error("invalid_unsigned_integer");
    size_t consumed = 0;
    try {
        const int base = text.size() > 2 && text[0] == L'0' && (text[1] == L'x' || text[1] == L'X') ? 16 : 10;
        uint64_t result = std::stoull(text, &consumed, base);
        if (consumed != text.size()) throw Error("invalid_unsigned_integer");
        return result;
    } catch (const std::exception&) { throw Error("invalid_unsigned_integer"); }
}
uint64_t creationTime(HANDLE process) {
    FILETIME c{}, e{}, k{}, u{};
    require(GetProcessTimes(process, &c, &e, &k, &u) != 0, "process_times_failed");
    return (static_cast<uint64_t>(c.dwHighDateTime) << 32) | c.dwLowDateTime;
}
std::wstring finalPath(HANDLE file) {
    std::wstring result(32768, L'\0');
    DWORD n = GetFinalPathNameByHandleW(file, result.data(), static_cast<DWORD>(result.size()), FILE_NAME_NORMALIZED);
    require(n && n < result.size(), "canonical_path_failed");
    result.resize(n);
    std::transform(result.begin(), result.end(), result.begin(), [](wchar_t c) { return static_cast<wchar_t>(std::towlower(c)); });
    return result;
}
BY_HANDLE_FILE_INFORMATION fileInfo(HANDLE file) {
    BY_HANDLE_FILE_INFORMATION result{};
    require(GetFileInformationByHandle(file, &result) != 0, "file_identity_failed");
    return result;
}
bool sameFile(const BY_HANDLE_FILE_INFORMATION& a, const BY_HANDLE_FILE_INFORMATION& b) {
    return a.nNumberOfLinks > 0 && b.nNumberOfLinks > 0
        && a.dwVolumeSerialNumber == b.dwVolumeSerialNumber && a.nFileIndexHigh == b.nFileIndexHigh && a.nFileIndexLow == b.nFileIndexLow
        && a.nFileSizeHigh == b.nFileSizeHigh && a.nFileSizeLow == b.nFileSizeLow
        && CompareFileTime(&a.ftLastWriteTime, &b.ftLastWriteTime) == 0;
}
std::string sha256(HANDLE file) {
    Measure measured(metrics.hash);
    BCRYPT_ALG_HANDLE algorithm = nullptr;
    BCRYPT_HASH_HANDLE hash = nullptr;
    std::vector<unsigned char> digest(32), buffer(1024 * 1024);
    auto cleanup = [&]() { if (hash) BCryptDestroyHash(hash); if (algorithm) BCryptCloseAlgorithmProvider(algorithm, 0); };
    try {
        if (BCryptOpenAlgorithmProvider(&algorithm, BCRYPT_SHA256_ALGORITHM, nullptr, 0) < 0 || BCryptCreateHash(algorithm, &hash, nullptr, 0, nullptr, 0, 0) < 0) throw Error("sha256_init_failed");
        LARGE_INTEGER zero{};
        require(SetFilePointerEx(file, zero, nullptr, FILE_BEGIN) != 0, "hash_seek_failed");
        for (;;) {
            DWORD n = 0;
            require(ReadFile(file, buffer.data(), static_cast<DWORD>(buffer.size()), &n, nullptr) != 0, "hash_read_failed");
            if (!n) break;
            if (BCryptHashData(hash, buffer.data(), n, 0) < 0) throw Error("sha256_update_failed");
        }
        if (BCryptFinishHash(hash, digest.data(), static_cast<ULONG>(digest.size()), 0) < 0) throw Error("sha256_finish_failed");
    } catch (...) { cleanup(); throw; }
    cleanup();
    return bytesHex(digest);
}
struct Region {
    uint64_t start, allocation, size;
    DWORD protect, type;
    bool operator==(const Region& other) const {
        return start == other.start && allocation == other.allocation && size == other.size && protect == other.protect && type == other.type;
    }
};
std::string regionDiagnostic(const Region* region, DWORD state) {
    if (!region) return "null";
    return "{\"start\":" + quote(hex(region->start)) + ",\"allocation\":" + quote(hex(region->allocation))
        + ",\"size\":" + std::to_string(region->size) + ",\"protect\":" + std::to_string(region->protect)
        + ",\"type\":" + std::to_string(region->type) + ",\"state\":" + std::to_string(state) + "}";
}
Error changedMapping(const char* stage, const char* target, uint64_t address, uint64_t size,
                     const Region* before, const Region* after, DWORD afterState = MEM_COMMIT) {
    return Error("memory_mapping_changed", 0, failureRange(stage, target, address, size)
        + ",\"previous_region\":" + regionDiagnostic(before, MEM_COMMIT)
        + ",\"observed_region\":" + regionDiagnostic(after, afterState) + "}");
}
void compareRegions(const std::vector<Region>& before, const std::vector<Region>& after,
                    const char* stage, const char* target, uint64_t address, uint64_t size) {
    const auto firstChange = std::mismatch(before.begin(), before.end(), after.begin(), after.end());
    if (firstChange.first != before.end() || firstChange.second != after.end())
        throw changedMapping(stage, target, address, size,
            firstChange.first == before.end() ? nullptr : &*firstChange.first,
            firstChange.second == after.end() ? nullptr : &*firstChange.second);
}
// Searches skip guard pages and memory shared with the graphics card. Reading the latter is about 60 times
// slower than normal memory, and game objects do not live there.
constexpr DWORD kSearchAvoids = PAGE_GUARD | PAGE_NOCACHE | PAGE_WRITECOMBINE;
SIZE_T queryMemory(HANDLE process, uint64_t cursor, MEMORY_BASIC_INFORMATION& info) {
    Measure measured(metrics.query);
    return VirtualQueryEx(process, reinterpret_cast<void*>(cursor), &info, sizeof(info));
}
std::vector<Region> regions(HANDLE process, uint64_t address, size_t size) {
    if (!size || address > std::numeric_limits<uint64_t>::max() - size) throw Error("invalid_read_range");
    std::vector<Region> result;
    uint64_t cursor = address, end = address + size;
    while (cursor < end) {
        MEMORY_BASIC_INFORMATION info{};
        require(queryMemory(process, cursor, info) == sizeof(info), "virtual_query_failed");
        const DWORD protection = info.Protect & 0xff;
        const bool readable = protection == PAGE_READONLY || protection == PAGE_READWRITE || protection == PAGE_WRITECOPY || protection == PAGE_EXECUTE_READ || protection == PAGE_EXECUTE_READWRITE || protection == PAGE_EXECUTE_WRITECOPY;
        if (info.State != MEM_COMMIT || !readable || (info.Protect & PAGE_GUARD)) throw Error("range_not_readable");
        const uint64_t start = reinterpret_cast<uint64_t>(info.BaseAddress), allocation = reinterpret_cast<uint64_t>(info.AllocationBase);
        if (!info.RegionSize || start > cursor || start > std::numeric_limits<uint64_t>::max() - info.RegionSize || start + info.RegionSize <= cursor) throw Error("invalid_memory_region");
        result.push_back({start, allocation, info.RegionSize, info.Protect, info.Type});
        cursor = std::min(end, start + info.RegionSize);
    }
    return result;
}
uint64_t systemPageSize() {
    static const uint64_t value = []() -> uint64_t {
        SYSTEM_INFO info{}; GetSystemInfo(&info);
        const uint64_t size = info.dwPageSize;
        if (!size || size > 1048576 || (size & (size - 1))) throw Error("invalid_system_page_size");
        return size;
    }();
    return value;
}
Region initialRangeForPage(HANDLE process, uint64_t page) {
    const auto size = systemPageSize();
    // The returned range is an initial, packet-local attribute witness. Later
    // reads may use that query's attributes; it does not prove that attributes
    // remained unchanged between this query and those reads.
    const auto queried = regions(process, page, static_cast<size_t>(size));
    if (queried.size() != 1 || queried[0].start > page ||
            queried[0].start + queried[0].size < page + size) throw Error("invalid_memory_region");
    return queried[0];
}
bool coversObservedPage(const Region& actual, const Region& expected) {
    return actual.size && actual.start <= expected.start
        && actual.start <= std::numeric_limits<uint64_t>::max() - actual.size
        && actual.start + actual.size >= expected.start + expected.size;
}
void revalidateObservedPage(const Region& expected, const Region& actual, DWORD state) {
    if (state != MEM_COMMIT || !coversObservedPage(actual, expected) || actual.allocation != expected.allocation
            || actual.protect != expected.protect || actual.type != expected.type)
        throw changedMapping("packet_end", "recorded_page", expected.start, expected.size, &expected, &actual, state);
}
// Internal only: callers must establish readable ranges and revalidate their
// mappings at the end of the enclosing read or batch.
void readInto(HANDLE process, uint64_t address, void* dest, size_t size, const std::function<void()>& onFail) {
    SIZE_T actual = 0;
    Measure measured(metrics.rpm);
    if (ReadProcessMemory(process, reinterpret_cast<void*>(address), dest, size, &actual) == 0 || actual != size) {
        const DWORD code = GetLastError();
        if (onFail) onFail();
        throw Error("read_failed_or_partial", code);
    }
    metrics.bytesRead += actual;
}
void readInto(HANDLE process, uint64_t address, void* dest, size_t size) {
    SIZE_T actual = 0;
    Measure measured(metrics.rpm);
    require(ReadProcessMemory(process, reinterpret_cast<void*>(address), dest, size, &actual) != 0 && actual == size, "read_failed_or_partial");
    metrics.bytesRead += actual;
}
std::vector<unsigned char> readValidatedRange(HANDLE process, uint64_t address, size_t size) {
    std::vector<unsigned char> result(size);
    readInto(process, address, result.data(), size);
    return result;
}
std::vector<unsigned char> read(HANDLE process, uint64_t address, size_t size, const char* target = "data") {
    auto before = regions(process, address, size);
    auto result = readValidatedRange(process, address, size);
    compareRegions(before, regions(process, address, size), "read_mapping_recheck", target, address, size);
    return result;
}
void revalidateRegions(HANDLE process, const std::vector<Region>& mapping, const char* stage) {
    for (const auto& expected : mapping) {
        MEMORY_BASIC_INFORMATION info{};
        require(queryMemory(process, expected.start, info) == sizeof(info), "virtual_query_failed");
        const Region actual{reinterpret_cast<uint64_t>(info.BaseAddress), reinterpret_cast<uint64_t>(info.AllocationBase), info.RegionSize, info.Protect, info.Type};
        if (info.State != MEM_COMMIT || !(expected == actual))
            throw changedMapping(stage, "recorded_region", expected.start, expected.size, &expected, &actual, info.State);
    }
}
bool covered(const std::vector<Region>& mapping, uint64_t address, size_t size) {
    uint64_t cursor = address;
    const uint64_t end = address + size;
    while (cursor < end) {
        const auto found = std::find_if(mapping.begin(), mapping.end(), [cursor](const Region& region) { return region.start <= cursor && cursor - region.start < region.size; });
        if (found == mapping.end()) return false;
        cursor = std::min(end, found->start + found->size);
    }
    return true;
}
// Optional served scope only. Initial queries describe ranges, but only pages
// actually accessed (including owner/vtable/image pages) enter the end ledger.
// Unaccessed pages in an initial range are not enrolled or compared at the end.
// Ordinary non-packet modes retain their strict full-region endpoint checks.
// Bytes emitted inside it are pending observations,
// never ordinary samples; only a matching successful end validates the scope.
// Endpoint checks cannot rule out ABA or make these separate reads atomic.
struct PacketScope {
    bool active = false;
    bool fastMode = false;
    bool expired = false;
    uint64_t id = 0, maximumCommands = 0, maximumMilliseconds = 0, commands = 0;
    uint64_t firstCommand = 0, lastCommand = 0;
    std::chrono::steady_clock::time_point started;
    std::vector<Region> mapping;
    std::vector<Region> initialRanges;
    std::unordered_map<uint64_t, uint64_t> anchors;
    std::unordered_map<uint64_t, size_t> recordedPageIndex;
    Region lastInitialRange{};
    bool hasLastInitialRange = false;
    std::string pendingStr;

    uint64_t elapsed() const {
        return static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - started).count());
    }
    void checkTime() const {
        if (active && (expired || elapsed() >= maximumMilliseconds)) throw Error("packet_time_limit_exceeded");
    }
    DWORD waitMilliseconds() const {
        const auto milliseconds = elapsed();
        if (expired || milliseconds >= maximumMilliseconds) throw Error("packet_time_limit_exceeded");
        return static_cast<DWORD>(maximumMilliseconds - milliseconds);
    }
    void begin(uint64_t commandId, uint64_t count, uint64_t milliseconds, bool fast = false) {
        if (active) throw Error("packet_nested_begin");
        if (!count || count > 12000 || !milliseconds || milliseconds > 300000) throw Error("packet_limits_invalid");
        id = commandId; maximumCommands = count; maximumMilliseconds = milliseconds; fastMode = fast; expired = false;
        commands = firstCommand = lastCommand = 0; mapping.clear(); initialRanges.clear(); anchors.clear();
        recordedPageIndex.clear(); lastInitialRange = {}; hasLastInitialRange = false;
        if (!fast) { mapping.reserve(256); recordedPageIndex.reserve(256); }
        anchors.reserve(256);
        pendingStr = ",\"packet_id\":" + std::to_string(id) + ",\"pending\":true,\"validated\":false,\"product_eligible\":false,\"aba_excluded\":false";
        started = std::chrono::steady_clock::now(); active = true;
    }
    void releaseStorage() {
        mapping.clear();
        initialRanges.clear();
        anchors.clear();
        recordedPageIndex.clear();
        lastInitialRange = {};
        hasLastInitialRange = false;
    }
    void reset() {
        active = false;
        fastMode = false;
        expired = false;
        id = 0;
        maximumCommands = 0;
        maximumMilliseconds = 0;
        commands = 0;
        firstCommand = 0;
        lastCommand = 0;
        started = {};
        mapping.clear();
        initialRanges.clear();
        anchors.clear();
        recordedPageIndex.clear();
        lastInitialRange = {};
        hasLastInitialRange = false;
        pendingStr.clear();
    }
    const char* pendingMappingValidation() const {
        return fastMode ? "packet_rpm_anchors_fast_v1" : "packet_observed_pages_ranges_end_pending_v3";
    }
    const char* endMappingValidation() const {
        return fastMode ? "packet_rpm_anchors_fast_v1" : "packet_observed_pages_initial_ranges_and_end_v3";
    }
    void command(uint64_t commandId) {
        checkTime();
        if (commands >= maximumCommands) throw Error("packet_command_limit_exceeded");
        ++commands; if (!firstCommand) firstCommand = commandId; lastCommand = commandId;
    }
    void ensure(HANDLE process, uint64_t address, size_t size, const char* target) {
        checkTime();
        if (!size || address > std::numeric_limits<uint64_t>::max() - size) throw Error("invalid_read_range");
        if (fastMode) { (void)target; return; }
        const auto pageSize = systemPageSize();
        const auto first = address - address % pageSize;
        const auto lastAddress = address + size - 1;
        const auto last = lastAddress - lastAddress % pageSize;
        if (last > std::numeric_limits<uint64_t>::max() - pageSize) throw Error("invalid_read_range");
        for (uint64_t page = first;; page += pageSize) {
            checkTime();
            if (recordedPageIndex.find(page) == recordedPageIndex.end()) {
                if (mapping.size() >= 65536) throw Error("packet_mapping_limit_exceeded");
                const Region requestedPage{page, 0, pageSize, 0, 0};
                if (!hasLastInitialRange || !coversObservedPage(lastInitialRange, requestedPage)) {
                    auto found = std::find_if(initialRanges.begin(), initialRanges.end(),
                        [&requestedPage](const Region& range) { return coversObservedPage(range, requestedPage); });
                    if (found == initialRanges.end()) {
                        if (initialRanges.size() >= 65536) throw Error("packet_mapping_limit_exceeded");
                        initialRanges.push_back(initialRangeForPage(process, page));
                        found = initialRanges.end() - 1;
                    }
                    lastInitialRange = *found;
                    hasLastInitialRange = true;
                }
                // Store this page's baseline from a covering initial query.
                // A newly accessed page is not a fresh query-time observation.
                const size_t index = mapping.size();
                mapping.push_back({page, lastInitialRange.allocation, pageSize, lastInitialRange.protect, lastInitialRange.type});
                recordedPageIndex.emplace(page, index);
            }
            if (page == last) break;
        }
        (void)target; // Retained for the non-packet caller's request diagnostics.
        checkTime();
    }
    template <typename Predicate>
    void checkRecordedPages(uint64_t address, size_t size, Predicate&& predicate, const char* reason) const {
        if (!size || address > std::numeric_limits<uint64_t>::max() - size) throw Error("invalid_read_range");
        if (fastMode) return;
        const auto pageSize = systemPageSize();
        const auto first = address - address % pageSize;
        const auto lastAddress = address + size - 1;
        const auto last = lastAddress - lastAddress % pageSize;
        if (last > std::numeric_limits<uint64_t>::max() - pageSize) throw Error("invalid_read_range");
        for (uint64_t page = first;; page += pageSize) {
            const auto found = recordedPageIndex.find(page);
            if (found == recordedPageIndex.end() || !predicate(mapping[found->second])) throw Error(reason);
            if (page == last) break;
        }
    }
    void anchor(HANDLE process, uint64_t slot, uint64_t expected) {
        ensure(process, slot, 8, "owner_slot");
        const auto found = anchors.find(slot);
        if (found != anchors.end() && found->second != expected) throw Error("packet_anchor_changed");
        if (found == anchors.end()) {
            if (anchors.size() >= 24000) throw Error("packet_anchor_limit_exceeded");
            anchors.emplace(slot, expected);
        }
    }
    uint64_t validate(HANDLE process, const std::function<void()>& identity, uint64_t* captureWindowNs = nullptr) const {
        checkTime(); identity();
        const uint64_t qpcStart = qpcNowNs();
        for (const auto& anchor : anchors) {
            uint64_t actual = 0;
            readInto(process, anchor.first, &actual, sizeof(actual), identity);
            if (actual != anchor.second) throw Error::changedAnchor(anchor.first, anchor.second, actual);
            checkTime();
        }
        const uint64_t qpcEnd = qpcNowNs();
        if (captureWindowNs) *captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
        if (fastMode) {
            identity(); checkTime();
            return 0;
        }
        // An end query describes all pages in its current returned range. Share
        // that one end witness only across recorded pages wholly inside it,
        // comparing each page's attributes from its covering initial query. The range
        // never enrolls unobserved gaps, and is never reused at first use or in
        // another packet. Sorted traversal avoids repeatedly querying suffixes.
        auto pages = mapping;
        std::sort(pages.begin(), pages.end(), [](const Region& a, const Region& b) { return a.start < b.start; });
        checkTime();
        Region observed{};
        DWORD observedState = 0;
        uint64_t endQueries = 0;
        for (const auto& page : pages) {
            checkTime();
            if (!coversObservedPage(observed, page)) {
                MEMORY_BASIC_INFORMATION info{};
                require(queryMemory(process, page.start, info) == sizeof(info), "virtual_query_failed");
                ++endQueries;
                observed = {reinterpret_cast<uint64_t>(info.BaseAddress), reinterpret_cast<uint64_t>(info.AllocationBase),
                            info.RegionSize, info.Protect, info.Type};
                observedState = info.State;
            }
            revalidateObservedPage(page, observed, observedState);
            checkTime();
        }
        identity(); checkTime();
        return endQueries;
    }
    const std::string& pending() const {
        return pendingStr;
    }
};

// A collector-owned blocking reader signals arrival; the serving thread waits
// on that event, target exit, or the exact packet deadline. At most four 16384-byte
// chunks can be queued. No polling sleep and no thread in the target process.
class ServerInput {
    struct Chunk { std::string bytes; uint64_t newlines = 0; DWORD error = 0; bool eof = false; };
    struct ReaderState {
        HANDLE input = GetStdHandle(STD_INPUT_HANDLE);
        Handle ready{CreateEventW(nullptr, TRUE, FALSE, nullptr)};
        Handle stopping{CreateEventW(nullptr, TRUE, FALSE, nullptr)};
        Handle room{CreateSemaphoreW(nullptr, 4, 4, nullptr)};
        mutable std::mutex mutex;
        std::deque<Chunk> queue;
        std::atomic<uint64_t> queuedNewlines{0};
        ReaderState() {
            require(input != nullptr && input != INVALID_HANDLE_VALUE, "server_input_handle_invalid");
            require(ready.value && stopping.value && room.value, "server_input_events_failed");
        }
    };
    std::shared_ptr<ReaderState> state = std::make_shared<ReaderState>();
    std::thread reader;
    std::string buffered;
    size_t cursor = 0;
    bool ended = false;
    bool shutdownOk = true;

    Chunk receive(PacketScope* packet, HANDLE process, const std::function<void()>& check) {
        for (;;) {
            {
                std::lock_guard<std::mutex> lock(state->mutex);
                if (!state->queue.empty()) {
                    auto chunk = std::move(state->queue.front()); state->queue.pop_front();
                    if (chunk.newlines) state->queuedNewlines.fetch_sub(chunk.newlines, std::memory_order_release);
                    if (state->queue.empty()) ResetEvent(state->ready);
                    require(ReleaseSemaphore(state->room, 1, nullptr) != 0, "server_input_signal_failed");
                    return chunk;
                }
                ResetEvent(state->ready);
            }
            if (packet && !packet->fastMode) packet->checkTime();
            const HANDLE signals[] = {state->ready, process};
            DWORD waitMs = INFINITE;
            if (packet) {
                if (packet->fastMode) {
                    const uint64_t elapsedMs = packet->elapsed();
                    if (packet->expired || elapsedMs >= packet->maximumMilliseconds) {
                        packet->expired = true;
                        packet->releaseStorage();
                        waitMs = INFINITE;
                    } else {
                        waitMs = static_cast<DWORD>(std::min<uint64_t>(200ULL, packet->maximumMilliseconds - elapsedMs));
                    }
                } else {
                    waitMs = packet->waitMilliseconds();
                }
            }
            const auto result = WaitForMultipleObjects(packet ? 2 : 1, signals, FALSE, waitMs);
            if (result == WAIT_OBJECT_0) continue;
            if (packet && result == WAIT_OBJECT_0 + 1) { check(); throw Error("process_exited_or_identity_changed"); }
            if (packet && result == WAIT_TIMEOUT) { if (!packet->fastMode) packet->checkTime(); check(); continue; }
            throw Error("server_input_wait_failed", GetLastError());
        }
    }
public:
    enum class Result { line, eof, tooLong };
    ServerInput() : reader([shared = state]() {
        const HANDLE signals[] = {shared->stopping, shared->room};
        for (;;) {
            const auto slot = WaitForMultipleObjects(2, signals, FALSE, INFINITE);
            if (slot == WAIT_OBJECT_0) break;
            Chunk chunk;
            if (slot != WAIT_OBJECT_0 + 1) { chunk.error = GetLastError(); if (!chunk.error) chunk.error = ERROR_GEN_FAILURE; }
            else {
                if (WaitForSingleObject(shared->stopping, 0) == WAIT_OBJECT_0) break;
                char bytes[16384]; DWORD count = 0;
                if (!ReadFile(shared->input, bytes, sizeof(bytes), &count, nullptr)) {
                    const auto error = GetLastError();
                    if (error == ERROR_BROKEN_PIPE || error == ERROR_HANDLE_EOF) chunk.eof = true;
                    else chunk.error = error;
                } else if (!count) chunk.eof = true;
                else {
                    chunk.bytes.assign(bytes, count);
                    chunk.newlines = static_cast<uint64_t>(std::count(chunk.bytes.begin(), chunk.bytes.end(), '\n'));
                }
            }
            const bool terminal = chunk.eof || chunk.error;
            {
                std::lock_guard<std::mutex> lock(shared->mutex);
                const uint64_t newlines = chunk.newlines;
                shared->queue.push_back(std::move(chunk));
                if (newlines) shared->queuedNewlines.fetch_add(newlines, std::memory_order_release);
                SetEvent(shared->ready);
            }
            if (terminal) break;
        }
    }) {}
    ~ServerInput() { close(); }
    bool close() {
        if (!reader.joinable()) return shutdownOk;
        SetEvent(state->stopping);
        // Retry cancellation across the small race before ReadFile is issued.
        // Each retry blocks on the reader's own handle; this is not an input poll.
        for (unsigned attempt = 0; attempt < 20; ++attempt) {
            CancelSynchronousIo(reader.native_handle());
            const auto stopped = WaitForSingleObject(reader.native_handle(), 50);
            if (stopped == WAIT_OBJECT_0) { reader.join(); return true; }
            if (stopped != WAIT_TIMEOUT) break;
        }
        // An OS cancellation failure must not hang the helper or free memory a
        // blocked reader still uses. Its shared state lives until process exit;
        // the caller reports failure and this collector exits, never the target.
        shutdownOk = false; reader.detach(); return false;
    }
    bool pipe() const { return GetFileType(state->input) == FILE_TYPE_PIPE; }
    bool hasPendingLine() const {
        return buffered.find('\n', cursor) != std::string::npos
            || state->queuedNewlines.load(std::memory_order_acquire) > 0;
    }
    bool hasPendingData() const {
        if (cursor < buffered.size()) return true;
        std::lock_guard<std::mutex> lock(state->mutex);
        return !state->queue.empty();
    }
    bool readExact(void* dest, size_t count, PacketScope* packet, HANDLE process, const std::function<void()>& check) {
        auto* out = static_cast<char*>(dest);
        size_t remaining = count;
        while (remaining > 0) {
            if (cursor < buffered.size()) {
                const size_t avail = buffered.size() - cursor;
                const size_t take = std::min(remaining, avail);
                std::memcpy(out, buffered.data() + cursor, take);
                cursor += take;
                out += take;
                remaining -= take;
                if (cursor == buffered.size()) {
                    buffered.clear();
                    cursor = 0;
                }
                continue;
            }
            if (ended) {
                if (remaining == count) return false;
                throw Error("binary_truncated_frame");
            }
            auto chunk = receive(packet, process, check);
            if (chunk.error) throw Error("server_input_read_failed", chunk.error);
            if (chunk.eof) ended = true;
            else {
                buffered = std::move(chunk.bytes);
                cursor = 0;
            }
        }
        return true;
    }
    Result next(std::string& output, PacketScope* packet, HANDLE process, const std::function<void()>& check) {
        output.clear(); bool oversized = false;
        for (;;) {
            const auto newline = buffered.find('\n', cursor);
            if (packet && !packet->fastMode && newline == std::string::npos && (!output.empty() || cursor < buffered.size() || oversized)) packet->checkTime();
            const auto endPos = newline == std::string::npos ? buffered.size() : newline;
            const auto count = endPos - cursor;
            if (!oversized) {
                if (output.size() + count > 4096) { oversized = true; output.clear(); }
                else output.append(buffered, cursor, count);
            }
            cursor = endPos + (newline == std::string::npos ? 0 : 1);
            if (cursor == buffered.size()) {
                buffered.clear();
                cursor = 0;
            }
            if (newline != std::string::npos) {
                if (!output.empty() && output.back() == '\r') output.pop_back();
                return oversized ? Result::tooLong : Result::line;
            }
            if (ended) return oversized ? Result::tooLong : (output.empty() ? Result::eof : Result::line);
            auto chunk = receive(packet, process, check);
            if (chunk.error) throw Error("server_input_read_failed", chunk.error);
            if (chunk.eof) ended = true;
            else { buffered = std::move(chunk.bytes); cursor = 0; }
        }
    }
};
uint64_t readOwner(HANDLE process, uint64_t slot) {
    auto bytes = read(process, slot, 8, "owner_slot");
    uint64_t value = 0; memcpy(&value, bytes.data(), 8); return value;
}
constexpr uint64_t kMaxReadSize = 65536;
constexpr uint64_t kMaxOwnerSpan = 67108864;
constexpr size_t kMaxBatchBytes = 262144;
constexpr unsigned kMaxDoubleReadRetries = 2;
enum class ProtocolMode { text, auto_mode, binary };
struct Options {
    DWORD pid = 0;
    std::wstring path;
    std::string sha;
    uint64_t creation = 0, rva = 0, address = 0, ownerSlot = 0, owner = 0, span = 65536;
    size_t size = 64;
    unsigned samples = 1, interval = 0;
    bool hasRva = false, hasAddress = false, fixture = false, serve = false;
    ProtocolMode protocol = ProtocolMode::text;
    std::vector<uint64_t> scanVtables;
    uint64_t scanStart = 0, scanEnd = 0, scanBudget = 512ULL * 1024 * 1024;
    unsigned scanMilliseconds = 15000, scanMaxHits = 64;
    size_t scanSnapshot = 512;
    uint64_t objectAddress = 0, expectedVtable = 0;
    bool hasObject = false, hasExpectedVtable = false;
    std::vector<std::pair<uint64_t, size_t>> fields;
};
Options parse(int argc, wchar_t** argv) {
    Options o;
    for (int i = 1; i < argc; ++i) {
        const std::wstring arg(argv[i]);
        if (arg == L"--fixture") { o.fixture = true; continue; }
        if (arg == L"--serve") { o.serve = true; continue; }
        if (arg == L"--metrics") { metrics.enabled = true; continue; }
        if (i + 1 >= argc) throw Error("missing_argument_value");
        const std::wstring value(argv[++i]);
        if (arg == L"--expected-path") o.path = value;
        else if (arg == L"--protocol") {
            if (value == L"text") o.protocol = ProtocolMode::text;
            else if (value == L"auto") o.protocol = ProtocolMode::auto_mode;
            else if (value == L"binary") o.protocol = ProtocolMode::binary;
            else throw Error("invalid_protocol_mode");
        }
        else if (arg == L"--expected-sha256") { o.sha = utf8(value); std::transform(o.sha.begin(), o.sha.end(), o.sha.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); }); }
        else if (arg == L"--pid") { auto n = number(value); if (!n || n > MAXDWORD) throw Error("invalid_pid"); o.pid = static_cast<DWORD>(n); }
        else if (arg == L"--expected-creation") o.creation = number(value);
        else if (arg == L"--rva") { o.rva = number(value); o.hasRva = true; }
        else if (arg == L"--address") { o.address = number(value); o.hasAddress = true; }
        else if (arg == L"--owner-address") o.ownerSlot = number(value);
        else if (arg == L"--expected-owner") o.owner = number(value);
        else if (arg == L"--owner-span") o.span = number(value);
        else if (arg == L"--size") { auto n = number(value); if (!n || n > kMaxReadSize) throw Error("read_size_must_be_1_to_65536"); o.size = static_cast<size_t>(n); }
        else if (arg == L"--samples") { auto n = number(value); if (!n || n > 100) throw Error("samples_must_be_1_to_100"); o.samples = static_cast<unsigned>(n); }
        else if (arg == L"--interval-ms") { auto n = number(value); if (n > 5000) throw Error("interval_must_be_0_to_5000"); o.interval = static_cast<unsigned>(n); }
        else if (arg == L"--scan-vtable-rva") { if (o.scanVtables.size() >= 16) throw Error("scan_supports_at_most_16_vtables"); o.scanVtables.push_back(number(value)); }
        else if (arg == L"--scan-start") o.scanStart = number(value);
        else if (arg == L"--scan-end") o.scanEnd = number(value);
        else if (arg == L"--scan-budget-bytes") { o.scanBudget = number(value); if (o.scanBudget < 8 || o.scanBudget > 16ULL * 1024 * 1024 * 1024) throw Error("scan_budget_must_be_8_to_16GiB"); }
        else if (arg == L"--scan-time-ms") { auto n = number(value); if (!n || n > 60000) throw Error("scan_time_must_be_1_to_60000"); o.scanMilliseconds = static_cast<unsigned>(n); }
        else if (arg == L"--scan-max-hits") { auto n = number(value); if (!n || n > 1024) throw Error("scan_hits_must_be_1_to_1024"); o.scanMaxHits = static_cast<unsigned>(n); }
        else if (arg == L"--scan-snapshot-size") { auto n = number(value); if (n < 8 || n > 4096) throw Error("scan_snapshot_must_be_8_to_4096"); o.scanSnapshot = static_cast<size_t>(n); }
        else if (arg == L"--object-address") { o.objectAddress = number(value); o.hasObject = true; }
        else if (arg == L"--expected-vtable-rva") { o.expectedVtable = number(value); o.hasExpectedVtable = true; }
        else if (arg == L"--field") {
            const auto separator = value.find(L':');
            if (separator == std::wstring::npos) throw Error("field_requires_offset_colon_size");
            const auto offset = number(value.substr(0, separator)), size = number(value.substr(separator + 1));
            if (offset > 1048576 || !size || size > 4096 || offset + size > 1048576 || o.fields.size() >= 64) throw Error("field_range_invalid");
            o.fields.push_back({offset, static_cast<size_t>(size)});
        }
        else throw Error("unknown_argument");
    }
    if (o.fixture) { if (argc != 2) throw Error("fixture_cannot_target_process"); return o; }
    if (!o.pid || o.path.empty() || o.creation == 0 || o.sha.size() != 64 || !std::all_of(o.sha.begin(), o.sha.end(), [](char c) { return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'); })) throw Error("exact_process_identity_required");
    if (o.hasRva && o.hasAddress) throw Error("choose_rva_or_address");
    if (o.serve && (o.hasRva || o.hasAddress || o.hasObject || o.hasExpectedVtable || !o.scanVtables.empty() || !o.fields.empty() || o.ownerSlot || o.owner || o.samples != 1 || o.interval)) throw Error("serve_cannot_mix_with_other_modes");
    if (!o.scanVtables.empty() && (o.hasRva || o.hasAddress || o.hasObject || o.samples != 1 || o.ownerSlot || o.owner)) throw Error("scan_cannot_mix_with_direct_read");
    if (o.scanEnd && o.scanStart >= o.scanEnd) throw Error("scan_range_invalid");
    if (o.hasAddress && (!o.ownerSlot || !o.owner || !o.span || o.span > kMaxOwnerSpan || o.address < o.owner || o.address - o.owner > o.span || o.size > o.span - (o.address - o.owner))) throw Error("absolute_read_requires_bounded_owner_anchor");
    if (o.hasObject || o.hasExpectedVtable || !o.fields.empty()) {
        if (!o.hasObject || !o.objectAddress || !o.hasExpectedVtable || o.fields.empty()) throw Error("object_snapshot_requires_address_vtable_and_fields");
        if (o.hasAddress || o.hasRva || o.owner || o.ownerSlot) throw Error("object_snapshot_cannot_mix_with_direct_read");
        size_t total = 0;
        for (const auto& field : o.fields) {
            total += field.second;
            if (o.objectAddress > std::numeric_limits<uint64_t>::max() - field.first - field.second) throw Error("field_address_overflow");
        }
        if (total > 4096) throw Error("object_snapshot_total_exceeds_4096");
    }
    return o;
}
int fixture() {
    static const uint64_t fixtureVtable[] = {0x1122334455667788ULL, 0x8877665544332211ULL};
    static volatile LONG64 fixtureModuleCounter = 0;
    static volatile uint64_t fixtureGraphPtr = 0;
    void* graphAllocation = nullptr;
    auto allocation = VirtualAlloc(nullptr, 8192, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    require(allocation != nullptr, "fixture_alloc_failed");
    auto wideAllocation = VirtualAlloc(nullptr, 16384, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    require(wideAllocation != nullptr, "fixture_alloc_failed");
    const auto wideAddress = reinterpret_cast<uint64_t>(wideAllocation), wideHigh = wideAddress + 8192;
    for (uint64_t page = 0; page < 4; ++page) {
        const uint64_t owner = wideAddress + page * 4096;
        memcpy(static_cast<char*>(wideAllocation) + page * 4096 + 64, &owner, 8);
    }
    memcpy(static_cast<char*>(wideAllocation) + 8192 + 128, &wideAddress, 8);
    constexpr char fixtureText[] = "EliteAccessOwnProcessFixture";
    memcpy(allocation, fixtureText, sizeof(fixtureText) - 1);
    const uint64_t fixtureOwner = reinterpret_cast<uint64_t>(allocation);
    memcpy(static_cast<char*>(allocation) + 64, &fixtureOwner, sizeof(fixtureOwner));
    const uint64_t table = reinterpret_cast<uint64_t>(fixtureVtable);
    // Searches must not read these, so an object planted here must never turn up.
    std::array<void*, 2> graphicsAllocations{};
    size_t graphicsCount = 0;
    for (const DWORD kind : {PAGE_WRITECOMBINE, PAGE_NOCACHE}) {
        auto graphics = VirtualAlloc(nullptr, 4096, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE | kind);
        require(graphics != nullptr, "fixture_alloc_failed");
        graphicsAllocations[graphicsCount++] = graphics;
        memcpy(graphics, &table, sizeof(table));
    }
    DWORD fixtureVtableProtection = 0;
    bool fixtureVtableProtectionChanged = false;
    memcpy(static_cast<char*>(allocation) + 256, &table, sizeof(table));
    memcpy(static_cast<char*>(allocation) + 512, &table, sizeof(table));
    DWORD oldProtection = 0;
    require(VirtualProtect(static_cast<char*>(allocation) + 4096, 4096, PAGE_NOACCESS, &oldProtection) != 0, "fixture_protect_failed");
    volatile uint64_t ownerSlot = reinterpret_cast<uint64_t>(allocation);
    std::atomic<bool> churning{false};
    std::atomic<bool> churnStarted{false};
    std::thread churn;
    auto stopChurn = [&]() { churning = false; if (churn.joinable()) churn.join(); };
    emit("fixture_ready", "{\"pid\":" + std::to_string(GetCurrentProcessId()) + ",\"creation_filetime\":" + quote(std::to_string(creationTime(GetCurrentProcess()))) + ",\"address\":" + quote(hex(reinterpret_cast<uint64_t>(allocation))) + ",\"owner_address\":" + quote(hex(reinterpret_cast<uint64_t>(&ownerSlot))) + ",\"heap_owner_address\":" + quote(hex(reinterpret_cast<uint64_t>(allocation) + 64)) + ",\"guard_address\":" + quote(hex(reinterpret_cast<uint64_t>(allocation) + 4096)) + ",\"wide_address\":" + quote(hex(wideAddress)) + ",\"wide_high_address\":" + quote(hex(wideHigh)) + ",\"vtable_rva\":" + quote(hex(table - reinterpret_cast<uint64_t>(GetModuleHandleW(nullptr)))) + "}");
    std::string command;
    while (std::getline(std::cin, command)) {
        if (command == "exit") break;
        if (command == "churn") {
            stopChurn();
            churnStarted.store(false, std::memory_order_relaxed);
            churning.store(true, std::memory_order_relaxed);
            churn = std::thread([&]() {
                auto counter = reinterpret_cast<volatile LONG64*>(static_cast<char*>(allocation) + 264);
                bool signaled = false;
                while (churning.load(std::memory_order_relaxed)) {
                    InterlockedIncrement64(counter);
                    InterlockedIncrement64(&fixtureModuleCounter);
                    if (!signaled) {
                        churnStarted.store(true, std::memory_order_release);
                        signaled = true;
                    }
                }
            });
            while (!churnStarted.load(std::memory_order_acquire)) Sleep(0);
            const auto rva = reinterpret_cast<uint64_t>(&fixtureModuleCounter)
                - reinterpret_cast<uint64_t>(GetModuleHandleW(nullptr));
            emit("fixture_churning", "{\"module_counter_rva\":" + quote(hex(rva)) + "}");
        }
        if (command == "stop-churn") { stopChurn(); emit("fixture_churn_stopped", "{}"); }
        if (command == "invalidate") { ownerSlot = 0; memset(static_cast<char*>(allocation) + 64, 0, 8); emit("fixture_invalidated", "{}"); }
        if (command == "relocate-owner") {
            constexpr char replacement[] = "FreshOwnedReplacement";
            memcpy(wideAllocation, replacement, sizeof(replacement) - 1);
            memcpy(static_cast<char*>(allocation) + 64, &wideAddress, sizeof(wideAddress));
            emit("fixture_owner_relocated", "{\"address\":" + quote(hex(wideAddress)) + "}");
        }
        if (command == "protect-readonly") {
            stopChurn();
            require(VirtualProtect(allocation, 4096, PAGE_READONLY, &oldProtection) != 0, "fixture_protect_failed");
            emit("fixture_readonly", "{}");
        }
        if (command == "protect-wide-last-readonly") {
            require(VirtualProtect(static_cast<char*>(wideAllocation) + 12288, 4096, PAGE_READONLY, &oldProtection) != 0, "fixture_protect_failed");
            emit("fixture_wide_last_readonly", "{}");
        }
        if (command == "protect-fixture-vtable-readwrite") {
            const auto pageSize = systemPageSize();
            DWORD previous = 0;
            require(VirtualProtect(reinterpret_cast<void*>(table - table % pageSize), static_cast<size_t>(pageSize),
                                   PAGE_READWRITE, &previous) != 0, "fixture_protect_failed");
            if (!fixtureVtableProtectionChanged) fixtureVtableProtection = previous;
            fixtureVtableProtectionChanged = true;
            emit("fixture_vtable_readwrite", "{}");
        }
        for (unsigned page = 0; page < 4; ++page) {
            const auto index = std::to_string(page);
            const auto prefix = "protect-wide-page-" + index + "-";
            const auto pageAddress = static_cast<char*>(wideAllocation) + page * 4096;
            for (const auto& entry : std::vector<std::pair<std::string, DWORD>>{
                    {"readonly", PAGE_READONLY}, {"readwrite", PAGE_READWRITE}, {"noaccess", PAGE_NOACCESS}}) {
                if (command == prefix + entry.first) {
                    require(VirtualProtect(pageAddress, 4096, entry.second, &oldProtection) != 0, "fixture_protect_failed");
                    emit(("fixture_wide_page_" + entry.first).c_str(), "{\"page_index\":" + index + "}");
                }
            }
            if (command == "decommit-wide-page-" + index) {
                require(VirtualFree(pageAddress, 4096, MEM_DECOMMIT) != 0, "fixture_decommit_failed");
                emit("fixture_wide_page_decommitted", "{\"page_index\":" + index + "}");
            }
        }
        if (command == "setup-graph") {
            if (!graphAllocation) {
                graphAllocation = VirtualAlloc(nullptr, 65536, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
                require(graphAllocation != nullptr, "fixture_alloc_failed");
            }
            memset(graphAllocation, 0, 65536);
            auto* g = static_cast<char*>(graphAllocation);
            const auto gAddr = reinterpret_cast<uint64_t>(graphAllocation);
            // 200-node intrusive doubly linked list at offset 0 (stride 64)
            for (size_t i = 0; i < 200; ++i) {
                char* np = g + i * 64;
                const uint64_t nextP = (i + 1 < 200) ? (gAddr + (i + 1) * 64) : 0ULL;
                const uint64_t prevP = (i > 0) ? (gAddr + (i - 1) * 64) : 0ULL;
                const uint64_t tag = (i % 2 == 0) ? 1ULL : 2ULL;
                const uint64_t val = 0xA000ULL + i;
                memcpy(np + 0x00, &nextP, 8);
                memcpy(np + 0x08, &prevP, 8);
                memcpy(np + 0x10, &tag, 8);
                memcpy(np + 0x18, &val, 8);
                memcpy(np + 0x20, &table, 8);
            }
            const uint64_t listHeadSlot = gAddr + 200 * 64;
            memcpy(g + 200 * 64, &gAddr, 8);

            // 3-node cycle at index 204..206
            const uint64_t cycBase = gAddr + 204 * 64;
            for (size_t i = 0; i < 3; ++i) {
                char* np = g + (204 + i) * 64;
                const uint64_t nextP = cycBase + ((i + 1) % 3) * 64;
                memcpy(np + 0x00, &nextP, 8);
            }
            const uint64_t cycSlot = gAddr + 208 * 64;
            memcpy(g + 208 * 64, &cycBase, 8);

            // 12-hop pointer chain at index 210..221 (next_off=0x10, backlink=0x18, vtable at 0)
            const uint64_t chainBase = gAddr + 210 * 64;
            const uint64_t idxTable = gAddr + 225 * 64;
            for (size_t h = 0; h < 12; ++h) {
                char* hp = g + (210 + h) * 64;
                const uint64_t nextP = (h + 1 < 12) ? (chainBase + (h + 1) * 64) : 0ULL;
                const uint64_t prevP = (h > 0) ? (chainBase + (h - 1) * 64) : 0ULL;
                const uint64_t idxVal = static_cast<uint64_t>(h);
                const uint64_t scaleIdx = 2ULL;
                memcpy(hp + 0x00, &table, 8);
                memcpy(hp + 0x10, &nextP, 8);
                memcpy(hp + 0x18, &prevP, 8);
                memcpy(hp + 0x20, &idxVal, 8);
                memcpy(hp + 0x28, &scaleIdx, 8);
                if (h == 0) memcpy(hp + 0x30, &idxTable, 8);
            }
            // Indexed table at index 225: entry[2] -> chainBase + 64 (hop 1)
            const uint64_t hop1 = chainBase + 64;
            memcpy(g + 225 * 64 + 16, &hop1, 8);
            const uint64_t chainSlot = gAddr + 230 * 64;
            memcpy(g + 230 * 64, &chainBase, 8);
            fixtureGraphPtr = chainBase;
            const uint64_t modPtrRva = reinterpret_cast<uint64_t>(&fixtureGraphPtr)
                - reinterpret_cast<uint64_t>(GetModuleHandleW(nullptr));
            emit("fixture_graph_ready",
                 "{\"list_head\":" + quote(hex(gAddr)) +
                 ",\"list_head_slot\":" + quote(hex(listHeadSlot)) +
                 ",\"cycle_head\":" + quote(hex(cycBase)) +
                 ",\"cycle_head_slot\":" + quote(hex(cycSlot)) +
                 ",\"chase_head\":" + quote(hex(chainBase)) +
                 ",\"chase_slot\":" + quote(hex(chainSlot)) +
                 ",\"chase_mod_rva\":" + quote(hex(modPtrRva)) +
                 ",\"indexed_table\":" + quote(hex(idxTable)) + "}");
        }
        if (command == "invalidate-vtables") { memset(static_cast<char*>(allocation) + 256, 0, 8); memset(static_cast<char*>(allocation) + 512, 0, 8); emit("fixture_vtables_invalidated", "{}"); }
        if (command == "release") { stopChurn(); ownerSlot = 0; VirtualFree(allocation, 0, MEM_RELEASE); allocation = nullptr; emit("fixture_released", "{}"); }
    }
    stopChurn();
    if (fixtureVtableProtectionChanged) {
        const auto pageSize = systemPageSize();
        require(VirtualProtect(reinterpret_cast<void*>(table - table % pageSize), static_cast<size_t>(pageSize),
                               fixtureVtableProtection, &oldProtection) != 0, "fixture_restore_failed");
    }
    for (void* graphics : graphicsAllocations) {
        if (graphics) VirtualFree(graphics, 0, MEM_RELEASE);
    }
    if (graphAllocation) VirtualFree(graphAllocation, 0, MEM_RELEASE);
    if (allocation) VirtualFree(allocation, 0, MEM_RELEASE);
    VirtualFree(wideAllocation, 0, MEM_RELEASE);
    return 0;
}
struct ObjectRequest {
    DWORD pid = 0;
    uint64_t creation = 0;
    const std::string* sha = nullptr;
    uint64_t objectAddress = 0;
    uint64_t expectedVtable = 0;
    unsigned samples = 1;
    unsigned interval = 0;
    const std::pair<uint64_t, size_t>* fields = nullptr;
    size_t fieldCount = 0;
};
struct ObjectScratch {
    std::vector<unsigned char>* firstRead = nullptr;
    std::vector<unsigned char>* secondRead = nullptr;
    std::string* payload = nullptr;
    std::string* emitBuf = nullptr;
    const std::string* identityFields = nullptr;
};
struct SortedObjectField {
    uint64_t offset;
    size_t size;
    size_t origIndex;
    size_t resultOffset;
};
struct CoalescedGroup {
    uint64_t startOffset;
    size_t spanSize;
    size_t sortedBegin;
    size_t sortedEnd;
};
void coalesceObjectFields(
    uint64_t objectAddress,
    const std::pair<uint64_t, size_t>* fields,
    size_t fieldCount,
    std::array<SortedObjectField, 64>& sortedFields,
    std::array<size_t, 64>& origResultOffsets,
    std::array<CoalescedGroup, 64>& groups,
    size_t& groupCount,
    size_t& maxSpanSize,
    size_t& totalFieldBytes) {
    totalFieldBytes = 0;
    for (size_t i = 0; i < fieldCount; ++i) {
        sortedFields[i] = {fields[i].first, fields[i].second, i, totalFieldBytes};
        origResultOffsets[i] = totalFieldBytes;
        totalFieldBytes += fields[i].second;
    }
    if (totalFieldBytes > 4096) throw Error("object_snapshot_total_exceeds_4096");
    std::sort(sortedFields.begin(), sortedFields.begin() + static_cast<ptrdiff_t>(fieldCount),
        [](const SortedObjectField& a, const SortedObjectField& b) {
            if (a.offset != b.offset) return a.offset < b.offset;
            if (a.size != b.size) return a.size < b.size;
            return a.origIndex < b.origIndex;
        });
    groupCount = 0;
    maxSpanSize = 0;
    for (size_t i = 0; i < fieldCount;) {
        const uint64_t groupStart = sortedFields[i].offset;
        uint64_t groupEnd = groupStart + sortedFields[i].size;
        size_t j = i + 1;
        while (j < fieldCount) {
            const auto& nextField = sortedFields[j];
            const uint64_t nextEnd = std::max(groupEnd, nextField.offset + nextField.size);
            if (nextEnd - groupStart > 4096) break;
            if (nextField.offset > groupEnd) {
                const uint64_t lastGroupPage = (objectAddress + groupEnd - 1) >> 12;
                const uint64_t firstNewPage = (objectAddress + nextField.offset) >> 12;
                if (firstNewPage > lastGroupPage + 1) break;
            }
            groupEnd = nextEnd;
            ++j;
        }
        const size_t spanSize = static_cast<size_t>(groupEnd - groupStart);
        maxSpanSize = std::max(maxSpanSize, spanSize);
        groups[groupCount++] = {groupStart, spanSize, i, j};
        i = j;
    }
}
void objectSnapshot(HANDLE process, const ObjectRequest& req, uint64_t base, uint64_t imageSize, const std::function<void()>& alive, uint64_t commandId = 0, PacketScope* packet = nullptr, bool flush = true, const ObjectScratch* scratch = nullptr) {
    if (req.expectedVtable >= imageSize || imageSize - req.expectedVtable < 8) throw Error("object_vtable_rva_outside_image");
    if (!req.fieldCount || req.fieldCount > 64) throw Error("field_range_invalid");
    const uint64_t expected = base + req.expectedVtable;
    std::vector<Region> originalMapping;
    if (packet) {
        packet->ensure(process, expected, 8, "vtable");
        packet->checkRecordedPages(expected, 8,
            [base](const Region& region) { return region.type == MEM_IMAGE && region.allocation == base; },
            "object_vtable_mapping_not_main_image");
        packet->ensure(process, req.objectAddress, 8, "object");
        packet->checkRecordedPages(req.objectAddress, 8,
            [](const Region& region) { return region.type == MEM_PRIVATE; },
            "object_address_not_private");
        packet->anchor(process, req.objectAddress, expected);
    } else {
        for (const auto& region : regions(process, expected, 8))
            if (region.type != MEM_IMAGE || region.allocation != base) throw Error("object_vtable_mapping_not_main_image");
        originalMapping = regions(process, req.objectAddress, 8);
        for (const auto& region : originalMapping) if (region.type != MEM_PRIVATE) throw Error("object_address_not_private");
    }
    std::array<SortedObjectField, 64> sortedFields{};
    std::array<size_t, 64> origResultOffsets{};
    std::array<CoalescedGroup, 64> groups{};
    size_t groupCount = 0;
    size_t maxSpanSize = 0;
    size_t totalFieldBytes = 0;
    coalesceObjectFields(req.objectAddress, req.fields, req.fieldCount, sortedFields, origResultOffsets, groups, groupCount, maxSpanSize, totalFieldBytes);
    std::vector<unsigned char> localFirst, localSecond;
    unsigned char* firstPtr = nullptr;
    unsigned char* secondPtr = nullptr;
    if (scratch && scratch->firstRead && scratch->secondRead
        && scratch->firstRead->size() >= maxSpanSize && scratch->secondRead->size() >= maxSpanSize) {
        firstPtr = scratch->firstRead->data();
        secondPtr = scratch->secondRead->data();
    } else {
        localFirst.resize(maxSpanSize);
        localSecond.resize(maxSpanSize);
        firstPtr = localFirst.data();
        secondPtr = localSecond.data();
    }
    std::string localPayload;
    std::string& payload = (scratch && scratch->payload) ? *scratch->payload : localPayload;
    auto checkObject = [&]() {
        alive();
        if (packet) packet->checkTime();
        uint64_t actual = 0;
        readInto(process, req.objectAddress, &actual, sizeof(actual));
        if (actual != expected) throw Error("object_vtable_mismatch");
    };
    struct FieldOutcome {
        bool ok = false;
        bool equal = false;
        DWORD win32Error = 0;
        std::string errorReason;
    };
    std::array<unsigned char, 4096> firstOutBuf{};
    std::array<unsigned char, 4096> secondOutBuf{};
    std::array<FieldOutcome, 64> outcomes{};
    std::string startedAt;
    startedAt.reserve(32);
    for (unsigned sample = 0; sample < req.samples; ++sample) {
        if (!packet) revalidateRegions(process, originalMapping, "object_before_sample");
        for (size_t i = 0; i < req.fieldCount; ++i) outcomes[i] = {};
        startedAt.clear();
        appendNowIso(startedAt);
        const uint64_t qpcStart = qpcNowNs();
        checkObject();
        auto mapping = originalMapping;
        for (size_t g = 0; g < groupCount; ++g) {
            const auto& grp = groups[g];
            const uint64_t spanAddr = req.objectAddress + grp.startOffset;
            const size_t groupFieldCount = grp.sortedEnd - grp.sortedBegin;
            auto allGroupFieldsEqual = [&]() -> bool {
                if (std::memcmp(firstPtr, secondPtr, grp.spanSize) == 0) return true;
                for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                    const auto& sf = sortedFields[k];
                    const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                    if (std::memcmp(firstPtr + rel, secondPtr + rel, sf.size) != 0) return false;
                }
                return true;
            };
            auto firstDifferingField = [&]() -> size_t {
                size_t bestIdx = std::numeric_limits<size_t>::max();
                for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                    const auto& sf = sortedFields[k];
                    const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                    if (std::memcmp(firstPtr + rel, secondPtr + rel, sf.size) != 0) {
                        bestIdx = std::min(bestIdx, sf.origIndex);
                    }
                }
                return bestIdx;
            };
            if (packet) {
                packet->ensure(process, spanAddr, grp.spanSize, "object_field");
                for (unsigned attempt = 0;; ++attempt) {
                    readInto(process, spanAddr, firstPtr, grp.spanSize);
                    checkObject();
                    readInto(process, spanAddr, secondPtr, grp.spanSize);
                    checkObject();
                    if (allGroupFieldsEqual()) break;
                    if (attempt >= kMaxDoubleReadRetries || packet->elapsed() >= packet->maximumMilliseconds) {
                        const size_t diffOrig = firstDifferingField();
                        const auto& diffField = req.fields[diffOrig];
                        size_t diffRel = 0;
                        for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                            if (sortedFields[k].origIndex == diffOrig) {
                                diffRel = static_cast<size_t>(sortedFields[k].offset - grp.startOffset);
                                break;
                            }
                        }
                        std::vector<unsigned char> firstVec(firstPtr + diffRel, firstPtr + diffRel + diffField.second);
                        std::vector<unsigned char> secondVec(secondPtr + diffRel, secondPtr + diffRel + diffField.second);
                        throw differentReads("object_field", req.objectAddress + diffField.first, firstVec, secondVec, false);
                    }
                }
                for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                    const auto& sf = sortedFields[k];
                    const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                    std::memcpy(firstOutBuf.data() + sf.resultOffset, firstPtr + rel, sf.size);
                    outcomes[sf.origIndex] = {true, true, 0, {}};
                }
            } else {
                bool spanOk = false;
                try {
                    std::vector<Region> spanExtra;
                    if (!covered(mapping, spanAddr, grp.spanSize)) {
                        spanExtra = regions(process, spanAddr, grp.spanSize);
                    }
                    readInto(process, spanAddr, firstPtr, grp.spanSize);
                    checkObject();
                    readInto(process, spanAddr, secondPtr, grp.spanSize);
                    checkObject();
                    for (const auto& region : spanExtra)
                        if (std::find(mapping.begin(), mapping.end(), region) == mapping.end()) mapping.push_back(region);
                    spanOk = true;
                } catch (const Error& error) {
                    const std::string errReason = error.what();
                    if (errReason == "process_exited_or_identity_changed" || errReason == "object_vtable_mismatch") throw;
                    if (groupFieldCount == 1) {
                        const auto& sf = sortedFields[grp.sortedBegin];
                        outcomes[sf.origIndex] = {false, false, error.win32, errReason};
                        checkObject();
                    } else {
                        std::vector<size_t> origList;
                        origList.reserve(groupFieldCount);
                        for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) origList.push_back(sortedFields[k].origIndex);
                        std::sort(origList.begin(), origList.end());
                        for (size_t origIdx : origList) {
                            const auto& field = req.fields[origIdx];
                            const uint64_t fAddr = req.objectAddress + field.first;
                            const size_t fSize = field.second;
                            const size_t resOff = origResultOffsets[origIdx];
                            try {
                                std::vector<Region> fieldExtra;
                                if (!covered(mapping, fAddr, fSize)) {
                                    fieldExtra = regions(process, fAddr, fSize);
                                }
                                readInto(process, fAddr, firstPtr, fSize);
                                checkObject();
                                readInto(process, fAddr, secondPtr, fSize);
                                const bool equal = std::memcmp(firstPtr, secondPtr, fSize) == 0;
                                std::memcpy(firstOutBuf.data() + resOff, firstPtr, fSize);
                                std::memcpy(secondOutBuf.data() + resOff, secondPtr, fSize);
                                for (const auto& region : fieldExtra)
                                    if (std::find(mapping.begin(), mapping.end(), region) == mapping.end()) mapping.push_back(region);
                                outcomes[origIdx] = {true, equal, 0, {}};
                            } catch (const Error& fError) {
                                if (std::string_view(fError.what()) == "process_exited_or_identity_changed") throw;
                                outcomes[origIdx] = {false, false, fError.win32, fError.what()};
                            }
                            checkObject();
                        }
                    }
                }
                if (spanOk) {
                    for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                        const auto& sf = sortedFields[k];
                        const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                        const bool equal = std::memcmp(firstPtr + rel, secondPtr + rel, sf.size) == 0;
                        std::memcpy(firstOutBuf.data() + sf.resultOffset, firstPtr + rel, sf.size);
                        std::memcpy(secondOutBuf.data() + sf.resultOffset, secondPtr + rel, sf.size);
                        outcomes[sf.origIndex] = {true, equal, 0, {}};
                    }
                }
            }
        }
        const uint64_t qpcEnd = qpcNowNs();
        const uint64_t captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
        payload.clear();
        payload.reserve(totalFieldBytes * (packet ? 2 : 4) + req.fieldCount * 128 + 512);
        payload += '{';
        if (commandId) {
            payload += "\"command_id\":";
            payload += std::to_string(commandId);
            payload += ',';
        }
        if (scratch && scratch->identityFields) {
            payload += *scratch->identityFields;
        } else {
            payload += "\"pid\":";
            payload += std::to_string(req.pid);
            payload += ",\"creation_filetime\":";
            payload += quote(std::to_string(req.creation));
            payload += ",\"build_id\":";
            payload += quote(*req.sha);
        }
        payload += ",\"sample\":";
        payload += std::to_string(sample + 1);
        payload += ",\"started_at\":\"";
        payload += startedAt;
        payload += "\",\"capture_window_ns\":";
        payload += std::to_string(captureWindowNs);
        payload += ",\"object_address\":\"";
        appendHexU64(payload, req.objectAddress);
        payload += "\",\"vtable_rva\":\"";
        appendHexU64(payload, req.expectedVtable);
        payload += "\",\"vtable_checked_per_field\":true,\"mapping_validation\":\"";
        payload += (packet ? packet->pendingMappingValidation() : "batch_start_and_end");
        payload += "\",\"fields\":[";
        for (size_t index = 0; index < req.fieldCount; ++index) {
            if (index) payload += ',';
            const auto& field = req.fields[index];
            const auto& outcome = outcomes[index];
            payload += "{\"offset\":\"";
            appendHexU64(payload, field.first);
            payload += "\",\"size\":";
            payload += std::to_string(field.second);
            if (outcome.ok) {
                const size_t resOff = origResultOffsets[index];
                const size_t fieldSize = field.second;
                const size_t hexLen = fieldSize * 2;
                payload.reserve(payload.size() + hexLen * (packet ? 1 : 2) + 64);
                payload += ",\"first_hex\":\"";
                const size_t hexStart = payload.size();
                appendBytesHex(payload, firstOutBuf.data() + resOff, fieldSize);
                if (!packet) {
                    payload += "\",\"second_hex\":\"";
                    if (outcome.equal) {
                        const size_t dstStart = payload.size();
                        payload.resize(dstStart + hexLen);
                        std::memcpy(payload.data() + dstStart, payload.data() + hexStart, hexLen);
                    } else {
                        appendBytesHex(payload, secondOutBuf.data() + resOff, fieldSize);
                    }
                }
                payload += "\",\"stable\":";
                payload += (outcome.equal ? "true" : "false");
                payload += ",\"error\":null";
            } else {
                payload += ",\"stable\":false,\"error\":";
                payload += quote(outcome.errorReason);
                payload += ",\"win32_error\":";
                payload += std::to_string(outcome.win32Error);
            }
            payload += '}';
        }
        payload += "],\"atomic_snapshot\":false,\"candidate_only\":true,\"owner_proven\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
        if (packet) payload += packet->pending();
        payload += '}';
        if (!packet) revalidateRegions(process, mapping, "object_after_sample");
        if (packet) {
            packet->checkTime();
            if (scratch && scratch->emitBuf) {
                emitFastLine(*scratch->emitBuf, "native_pending_object_snapshot", payload, flush);
            } else {
                std::string localEmit;
                emitFastLine(localEmit, "native_pending_object_snapshot", payload, flush);
            }
        } else {
            emit("native_object_snapshot", payload, true);
        }
        if (sample + 1 < req.samples && req.interval && WaitForSingleObject(process, req.interval) != WAIT_TIMEOUT) throw Error("process_exited_during_wait");
    }
}
void scanCandidates(HANDLE process, const Options& o, uint64_t base, uint64_t imageSize, const std::function<void()>& alive) {
    std::vector<uint64_t> values;
    for (auto rva : o.scanVtables) {
        if (rva >= imageSize || imageSize - rva < 8) throw Error("scan_vtable_rva_outside_image");
        for (const auto& region : regions(process, base + rva, 8))
            if (region.type != MEM_IMAGE || region.allocation != base) throw Error("scan_vtable_mapping_not_main_image");
        values.push_back(base + rva);
    }
    SYSTEM_INFO system{}; GetSystemInfo(&system);
    const uint64_t maximum = reinterpret_cast<uint64_t>(system.lpMaximumApplicationAddress) + 1;
    const uint64_t end = o.scanEnd ? std::min(o.scanEnd, maximum) : maximum;
    uint64_t cursor = o.scanStart ? o.scanStart : reinterpret_cast<uint64_t>(system.lpMinimumApplicationAddress);
    if (cursor >= end) throw Error("scan_range_invalid");
    const auto began = std::chrono::steady_clock::now();
    auto elapsedScanMs = [&began]() -> uint64_t {
        return static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - began).count());
    };
    uint64_t attempted = 0, readBytes = 0, queried = 0, errors = 0, skipped = 0;
    unsigned hits = 0;
    std::string stop = "range_exhausted";
    auto limit = [&]() {
        if (attempted >= o.scanBudget) { stop = "byte_budget"; return true; }
        if (elapsedScanMs() >= o.scanMilliseconds) { stop = "time_budget"; return true; }
        if (hits >= o.scanMaxHits) { stop = "hit_budget"; return true; }
        return false;
    };
    std::vector<unsigned char> buffer(65536);
    while (cursor < end && !limit()) {
        alive();
        MEMORY_BASIC_INFORMATION info{};
        if (queryMemory(process, cursor, info) != sizeof(info)) { stop = "virtual_query_failed"; break; }
        ++queried;
        const uint64_t regionBase = reinterpret_cast<uint64_t>(info.BaseAddress);
        if (!info.RegionSize || regionBase > cursor || regionBase > std::numeric_limits<uint64_t>::max() - info.RegionSize || regionBase + info.RegionSize <= cursor) throw Error("scan_region_invalid");
        const uint64_t regionEnd = std::min(end, regionBase + info.RegionSize);
        const DWORD protection = info.Protect & 0xff;
        const bool readable = protection == PAGE_READONLY || protection == PAGE_READWRITE || protection == PAGE_WRITECOPY || protection == PAGE_EXECUTE_READ || protection == PAGE_EXECUTE_READWRITE || protection == PAGE_EXECUTE_WRITECOPY;
        if (info.State != MEM_COMMIT || info.Type != MEM_PRIVATE || !readable || (info.Protect & kSearchAvoids)) { ++skipped; cursor = regionEnd; continue; }
        const Region scanMapping{regionBase, reinterpret_cast<uint64_t>(info.AllocationBase), info.RegionSize, info.Protect, info.Type};
        cursor = (cursor + 7) & ~7ULL;
        while (cursor + 8 <= regionEnd && !limit()) {
            alive();
            const auto length = static_cast<size_t>(std::min({regionEnd - cursor, o.scanBudget - attempted, 65536ULL}) & ~7ULL);
            if (length < 8) { stop = "byte_budget"; break; }
            attempted += length;
            try { readInto(process, cursor, buffer.data(), length); readBytes += length; }
            catch (const Error& error) {
                ++errors;
                emit("native_scan_error", "{\"address\":" + quote(hex(cursor)) + ",\"size\":" + std::to_string(length) + ",\"reason\":" + quote(error.what()) + ",\"win32_error\":" + std::to_string(error.win32) + ",\"runtime_semantics\":null}");
                cursor += length; continue;
            }
            size_t consumed = length;
            for (size_t pos = 0; pos + 8 <= length; pos += 8) {
                uint64_t value = 0; memcpy(&value, buffer.data() + pos, 8);
                const auto found = std::find(values.begin(), values.end(), value);
                if (found == values.end()) continue;
                const uint64_t candidate = cursor + pos;
                try {
                    const auto before = regions(process, candidate, o.scanSnapshot);
                    for (const auto& region : before) if (region.type != MEM_PRIVATE) throw Error("scan_candidate_not_private");
                    auto first = read(process, candidate, o.scanSnapshot);
                    auto second = read(process, candidate, o.scanSnapshot);
                    uint64_t current = 0; memcpy(&current, first.data(), 8);
                    if (current != value) throw Error("scan_candidate_vtable_changed");
                    if (first != second || before != regions(process, candidate, o.scanSnapshot)) throw Error("scan_candidate_unstable");
                    alive(); ++hits;
                    emit("native_scan_candidate", "{\"pid\":" + std::to_string(o.pid) + ",\"creation_filetime\":" + quote(std::to_string(o.creation)) + ",\"build_id\":" + quote(o.sha) + ",\"address\":" + quote(hex(candidate)) + ",\"vtable_rva\":" + quote(hex(value - base)) + ",\"allocation_base\":" + quote(hex(before.front().allocation)) + ",\"snapshot_size\":" + std::to_string(first.size()) + ",\"bytes_hex\":" + quote(bytesHex(first)) + ",\"double_read_equal\":true,\"candidate_only\":true,\"owner_proven\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null}");
                } catch (const Error& error) {
                    ++errors;
                    emit("native_scan_error", "{\"address\":" + quote(hex(candidate)) + ",\"reason\":" + quote(error.what()) + ",\"win32_error\":" + std::to_string(error.win32) + ",\"runtime_semantics\":null}");
                }
                if (hits >= o.scanMaxHits) { consumed = pos + 8; stop = "hit_budget"; break; }
            }
            cursor += consumed;
        }
        try { revalidateRegions(process, {scanMapping}, "scan_after_region"); }
        catch (const Error& error) {
            ++errors;
            emit("native_scan_error", "{\"address\":" + quote(hex(regionBase)) + ",\"reason\":" + quote(error.what()) + ",\"scope\":\"scanned_region_end\",\"runtime_semantics\":null}");
        }
        if (stop == "byte_budget" || limit()) break;
        cursor = regionEnd;
    }
    alive();
    emit("native_scan_summary", "{\"pid\":" + std::to_string(o.pid) + ",\"build_id\":" + quote(o.sha) + ",\"stop_reason\":" + quote(stop) + ",\"next_address\":" + quote(hex(cursor)) + ",\"requested_end\":" + quote(hex(end)) + ",\"bytes_attempted\":" + std::to_string(attempted) + ",\"bytes_read\":" + std::to_string(readBytes) + ",\"snapshot_read_bytes\":" + std::to_string(static_cast<uint64_t>(hits) * o.scanSnapshot * 2) + ",\"queried_regions\":" + std::to_string(queried) + ",\"skipped_regions\":" + std::to_string(skipped) + ",\"read_errors\":" + std::to_string(errors) + ",\"hits\":" + std::to_string(hits) + ",\"elapsed_ms\":" + std::to_string(elapsedScanMs()) + ",\"alignment\":8,\"memory_type\":\"MEM_PRIVATE\",\"search_complete\":" + (cursor >= end && errors == 0 ? "true" : "false") + ",\"runtime_semantics\":null}");
}
bool binaryOutputMode = false;
constexpr uint32_t kBinMagic = 0x42414445U;  // 'EDAB'
constexpr uint32_t kMaxBinBodyBytes = 16U * 1024U * 1024U;
namespace BinOp {
    constexpr uint16_t Quit = 0x0001;
    constexpr uint16_t Begin = 0x0002;
    constexpr uint16_t End = 0x0003;
    constexpr uint16_t Discard = 0x0004;
    constexpr uint16_t Read = 0x0010;
    constexpr uint16_t ReadBatch = 0x0011;
    constexpr uint16_t Module = 0x0012;
    constexpr uint16_t ObjectBatch = 0x0013;
    constexpr uint16_t Chase = 0x0020;
    constexpr uint16_t WalkList = 0x0021;
    constexpr uint16_t Bundle = 0x0022;
    constexpr uint16_t ScanVtable = 0x0030;
}
namespace BinRsp {
    constexpr uint16_t Ok = 0x8000;
    constexpr uint16_t Discarded = 0x8001;
    constexpr uint16_t Error = 0x8002;
    constexpr uint16_t ServerStopped = 0x8003;
    constexpr uint16_t Metrics = 0x8004;
}
namespace BinFlag {
    constexpr uint16_t Fast = 0x0001;
    constexpr uint16_t Soft = 0x0002;
    constexpr uint16_t SingleRead = 0x0004;
    constexpr uint16_t HasVarBindings = 0x0008;
    constexpr uint16_t Batch = 0x0010;
}
namespace BinMeta {
    constexpr uint32_t Fast = 0x0001;
    constexpr uint32_t SingleRead = 0x0002;
    constexpr uint32_t Soft = 0x0004;
    constexpr uint32_t Batch = 0x0008;
    constexpr uint32_t MainImageVerified = 0x0010;
    constexpr uint32_t OwnerAnchorChecked = 0x0020;
    constexpr uint32_t TornPossible = 0x0040;
    constexpr uint32_t DoubleReadEqual = 0x0080;
    constexpr uint32_t Validated = 0x0100;
    constexpr uint32_t Truncated = 0x0200;
    constexpr uint32_t Complete = 0x0400;
    constexpr uint32_t VtableChecked = 0x0800;
}
struct BinWriter {
    std::string buf;
    void clear() { buf.clear(); }
    void u8(uint8_t v) { buf.push_back(static_cast<char>(v)); }
    void u16(uint16_t v) {
        const char p[2] = {static_cast<char>(v & 0xff), static_cast<char>((v >> 8) & 0xff)};
        buf.append(p, 2);
    }
    void u32(uint32_t v) {
        char p[4]{};
        std::memcpy(p, &v, 4);
        buf.append(p, 4);
    }
    void u64(uint64_t v) {
        char p[8]{};
        std::memcpy(p, &v, 8);
        buf.append(p, 8);
    }
    void i64(int64_t v) {
        char p[8]{};
        std::memcpy(p, &v, 8);
        buf.append(p, 8);
    }
    void raw(const void* data, size_t n) {
        if (n) buf.append(static_cast<const char*>(data), n);
    }
    void str16(std::string_view s) {
        if (s.size() > 65535U) throw Error("binary_string_too_long");
        u16(static_cast<uint16_t>(s.size()));
        raw(s.data(), s.size());
    }
    void str32(std::string_view s) {
        if (s.size() > kMaxBinBodyBytes) throw Error("binary_string_too_long");
        u32(static_cast<uint32_t>(s.size()));
        raw(s.data(), s.size());
    }
};
struct BinReader {
    const unsigned char* data = nullptr;
    size_t size = 0;
    size_t pos = 0;
    size_t remaining() const { return size - pos; }
    void need(size_t n) const {
        if (n > size - pos) throw Error("binary_frame_malformed");
    }
    uint8_t u8() { need(1); return data[pos++]; }
    uint16_t u16() { need(2); uint16_t v = 0; std::memcpy(&v, data + pos, 2); pos += 2; return v; }
    uint32_t u32() { need(4); uint32_t v = 0; std::memcpy(&v, data + pos, 4); pos += 4; return v; }
    uint64_t u64() { need(8); uint64_t v = 0; std::memcpy(&v, data + pos, 8); pos += 8; return v; }
    int64_t i64() { need(8); int64_t v = 0; std::memcpy(&v, data + pos, 8); pos += 8; return v; }
    void skip(size_t n) { need(n); pos += n; }
    void ensureEnd() const { if (pos != size) throw Error("binary_frame_trailing_bytes"); }
};
void emitBinaryRawFrame(uint16_t rspOpcode, uint16_t flags, uint32_t commandId, const void* body, size_t bodyLen, bool flush = true) {
    if (bodyLen > kMaxBinBodyBytes) throw Error("binary_response_too_large");
    char hdr[16]{};
    const uint32_t magic = kBinMagic;
    const uint32_t len32 = static_cast<uint32_t>(bodyLen);
    std::memcpy(hdr + 0, &magic, 4);
    std::memcpy(hdr + 4, &rspOpcode, 2);
    std::memcpy(hdr + 6, &flags, 2);
    std::memcpy(hdr + 8, &commandId, 4);
    std::memcpy(hdr + 12, &len32, 4);
    std::cout.write(hdr, 16);
    if (bodyLen) std::cout.write(static_cast<const char*>(body), static_cast<std::streamsize>(bodyLen));
    if (flush) std::cout.flush();
}
void emitBinaryOk(uint16_t reqOpcode, uint32_t commandId, uint64_t packetId, uint64_t captureWindowNs, uint32_t metaFlags, const std::string& payload, bool flush = true) {
    BinWriter w;
    w.buf.reserve(28 + payload.size());
    w.u64(packetId);
    w.u64(qpcNowNs());
    w.u64(captureWindowNs);
    w.u32(metaFlags);
    w.raw(payload.data(), payload.size());
    emitBinaryRawFrame(BinRsp::Ok, reqOpcode, commandId, w.buf.data(), w.buf.size(), flush);
}
void emitBinaryError(uint32_t commandId, const Error& err, bool terminal, uint64_t packetId) {
    BinWriter w;
    w.u8(terminal ? 1 : 0);
    w.u32(static_cast<uint32_t>(err.win32));
    w.u64(packetId);
    w.u64(qpcNowNs());
    w.str16(err.what());
    w.str32(err.diagnostic);
    emitBinaryRawFrame(BinRsp::Error, 0, commandId, w.buf.data(), w.buf.size(), true);
}
void emitBinaryDiscarded(uint32_t commandId, uint64_t packetId, uint32_t commands, uint64_t elapsedMs, const std::string& reason,
                         const Error* anchorErr = nullptr, const uint32_t* failedOpIndex = nullptr) {
    BinWriter w;
    w.u64(packetId);
    w.u32(commands);
    w.u64(elapsedMs);
    w.u64(qpcNowNs());
    if (anchorErr && anchorErr->anchorMismatch) {
        w.u8(1);
        w.u64(anchorErr->anchorSlot);
        w.u64(anchorErr->expectedAnchor);
        w.u64(anchorErr->observedAnchor);
    } else {
        w.u8(0);
        w.u64(0);
        w.u64(0);
        w.u64(0);
    }
    if (failedOpIndex) {
        w.u8(1);
        w.u32(*failedOpIndex);
    } else {
        w.u8(0);
        w.u32(0);
    }
    w.str16(reason);
    emitBinaryRawFrame(BinRsp::Discarded, 0, commandId, w.buf.data(), w.buf.size(), true);
}

struct JsonVal {
    enum class Type { Null, Bool, Int, Str, Arr, Obj };
    Type type = Type::Null;
    bool bVal = false;
    int64_t iVal = 0;
    uint64_t uVal = 0;
    bool isUint = false;
    std::string sVal;
    std::vector<JsonVal> arr;
    std::vector<std::pair<std::string, JsonVal>> obj;
    const JsonVal* find(std::string_view key) const {
        if (type != Type::Obj) return nullptr;
        for (const auto& kv : obj) {
            if (kv.first == key) return &kv.second;
        }
        return nullptr;
    }
    uint64_t asU64() const {
        if (type == Type::Int) {
            if (iVal < 0 && !isUint) throw Error("invalid_unsigned_integer");
            return uVal;
        }
        if (type == Type::Str) return parseU64Ascii(sVal);
        throw Error("invalid_unsigned_integer");
    }
    int64_t asI64() const {
        if (type == Type::Int) return iVal;
        throw Error("invalid_signed_integer");
    }
    bool asBool() const {
        if (type == Type::Bool) return bVal;
        throw Error("invalid_boolean");
    }
    std::string_view asStr() const {
        if (type == Type::Str) return sVal;
        throw Error("invalid_string");
    }
};
class JsonParser {
    std::string_view s;
    size_t pos = 0;
    int depth = 0;
    void skipWs() {
        while (pos < s.size() && (s[pos] == ' ' || s[pos] == '\t' || s[pos] == '\r' || s[pos] == '\n')) ++pos;
    }
    char peek() { skipWs(); if (pos >= s.size()) throw Error("json_unexpected_eof"); return s[pos]; }
    std::string parseString() {
        skipWs();
        if (pos >= s.size() || s[pos] != '"') throw Error("json_expected_string");
        ++pos;
        std::string out;
        while (pos < s.size()) {
            char c = s[pos++];
            if (c == '"') return out;
            if (c == '\\') {
                if (pos >= s.size()) throw Error("json_bad_escape");
                char esc = s[pos++];
                switch (esc) {
                    case '"': out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/': out.push_back('/'); break;
                    case 'b': out.push_back('\b'); break;
                    case 'f': out.push_back('\f'); break;
                    case 'n': out.push_back('\n'); break;
                    case 'r': out.push_back('\r'); break;
                    case 't': out.push_back('\t'); break;
                    default: throw Error("json_unsupported_escape");
                }
            } else {
                out.push_back(c);
            }
        }
        throw Error("json_unterminated_string");
    }
public:
    explicit JsonParser(std::string_view input) : s(input) {}
    JsonVal parseValue() {
        if (++depth > 32) throw Error("json_too_deep");
        const char ch = peek();
        JsonVal v;
        if (ch == '"') {
            v.type = JsonVal::Type::Str;
            v.sVal = parseString();
        } else if (ch == '{') {
            v.type = JsonVal::Type::Obj;
            ++pos;
            if (peek() != '}') {
                for (;;) {
                    std::string k = parseString();
                    if (peek() != ':') throw Error("json_expected_colon");
                    ++pos;
                    v.obj.emplace_back(std::move(k), parseValue());
                    char sep = peek();
                    if (sep == '}') break;
                    if (sep != ',') throw Error("json_expected_comma");
                    ++pos;
                }
            }
            ++pos;
        } else if (ch == '[') {
            v.type = JsonVal::Type::Arr;
            ++pos;
            if (peek() != ']') {
                for (;;) {
                    v.arr.push_back(parseValue());
                    char sep = peek();
                    if (sep == ']') break;
                    if (sep != ',') throw Error("json_expected_comma");
                    ++pos;
                }
            }
            ++pos;
        } else if (s.substr(pos, 4) == "true") {
            v.type = JsonVal::Type::Bool; v.bVal = true; pos += 4;
        } else if (s.substr(pos, 5) == "false") {
            v.type = JsonVal::Type::Bool; v.bVal = false; pos += 5;
        } else if (s.substr(pos, 4) == "null") {
            v.type = JsonVal::Type::Null; pos += 4;
        } else if (ch == '-' || (ch >= '0' && ch <= '9')) {
            const bool neg = (ch == '-');
            if (neg) ++pos;
            if (pos >= s.size() || s[pos] < '0' || s[pos] > '9') throw Error("json_bad_number");
            uint64_t val = 0;
            while (pos < s.size() && s[pos] >= '0' && s[pos] <= '9') {
                const uint64_t d = static_cast<uint64_t>(s[pos++] - '0');
                if (val > (std::numeric_limits<uint64_t>::max() - d) / 10ULL) throw Error("json_number_overflow");
                val = val * 10ULL + d;
            }
            v.type = JsonVal::Type::Int;
            if (neg) {
                if (val > 9223372036854775808ULL) throw Error("json_number_overflow");
                v.iVal = (val == 9223372036854775808ULL) ? std::numeric_limits<int64_t>::min() : -static_cast<int64_t>(val);
                v.uVal = 0;
                v.isUint = false;
            } else {
                v.uVal = val;
                v.isUint = true;
                v.iVal = val <= static_cast<uint64_t>(std::numeric_limits<int64_t>::max())
                    ? static_cast<int64_t>(val) : std::numeric_limits<int64_t>::max();
            }
        } else {
            throw Error("json_unexpected_token");
        }
        --depth;
        return v;
    }
    void ensureEnd() { skipWs(); if (pos != s.size()) throw Error("json_trailing_tokens"); }
};
JsonVal parseJson(std::string_view input) {
    JsonParser p(input);
    auto v = p.parseValue();
    p.ensureEnd();
    return v;
}
bool isPlausibleUserPtr(uint64_t ptr, bool allowUnaligned = false) {
    return ptr >= 0x10000ULL && ptr < 0x7FFF00000000ULL && (allowUnaligned || (ptr & 7ULL) == 0ULL);
}

struct ChaseStepDesc {
    uint32_t nextOff = 0xFFFFFFFFU;
    uint64_t ptrMask = 0xFFFFFFFFFFFFFFFFULL;
    uint8_t ptrShift = 0;
    uint32_t span = 8;
    uint64_t expectedVtableRva = 0;
    uint32_t backlinkOff = 0xFFFFFFFFU;
    uint8_t backlinkMode = 0;
    uint64_t backlinkAddr = 0;
    uint8_t indexScale = 0;
    std::vector<std::pair<uint32_t, uint32_t>> captures;
};
struct ChaseDesc {
    uint8_t startKind = 0;
    uint64_t startAddrOrRva = 0;
    uint64_t ownerSlot = 0;
    uint64_t expectedOwner = 0;
    uint32_t startSpan = 8;
    uint16_t maxHops = 1;
    uint64_t stopAddr = 0;
    bool repeat = false;
    bool soft = false;
    bool doubleRead = true;
    bool allowUnaligned = false;
    std::vector<ChaseStepDesc> steps;
};
struct ChaseHopOut {
    uint64_t addr = 0;
    uint64_t ownerSlot = 0;
    std::vector<std::vector<unsigned char>> captures;
};
struct ChaseResult {
    std::string stopReason;
    std::vector<ChaseHopOut> hops;
    uint64_t captureWindowNs = 0;
    bool singleReadUsed = false;
};

ChaseDesc parseChaseBinary(BinReader& r, uint16_t flags) {
    ChaseDesc d;
    d.soft = (flags & BinFlag::Soft) != 0;
    d.doubleRead = (flags & BinFlag::SingleRead) == 0;
    d.startKind = r.u8();
    d.startAddrOrRva = r.u64();
    d.ownerSlot = r.u64();
    d.expectedOwner = r.u64();
    d.startSpan = r.u32();
    d.maxHops = r.u16();
    d.stopAddr = r.u64();
    d.repeat = r.u8() != 0;
    d.allowUnaligned = r.u8() != 0;
    const uint16_t nSteps = r.u16();
    if (!nSteps || nSteps > 64) throw Error("chase_steps_invalid");
    d.steps.resize(nSteps);
    for (uint16_t i = 0; i < nSteps; ++i) {
        auto& st = d.steps[i];
        st.nextOff = r.u32();
        st.ptrMask = r.u64();
        st.ptrShift = r.u8();
        st.span = r.u32();
        st.expectedVtableRva = r.u64();
        st.backlinkOff = r.u32();
        st.backlinkMode = r.u8();
        st.backlinkAddr = r.u64();
        st.indexScale = r.u8();
        const uint16_t nCaps = r.u16();
        if (nCaps > 16) throw Error("chase_captures_invalid");
        st.captures.resize(nCaps);
        for (uint16_t c = 0; c < nCaps; ++c) {
            const uint32_t off = r.u32();
            const uint32_t sz = r.u32();
            st.captures[c] = {off, sz};
        }
    }
    return d;
}
ChaseDesc parseChaseJson(const JsonVal& v, bool allowBindings = false) {
    if (v.type != JsonVal::Type::Obj) throw Error("chase_invalid_json");
    auto u64OrBind = [&](const JsonVal* f) -> uint64_t {
        if (allowBindings && f && f->type == JsonVal::Type::Obj) return 0ULL;
        return f->asU64();
    };
    ChaseDesc d;
    if (const auto* sk = v.find("start_kind")) {
        const auto s = sk->asStr();
        if (s == "heap") d.startKind = 0;
        else if (s == "module_rva") d.startKind = 1;
        else throw Error("chase_start_kind_invalid");
    } else {
        throw Error("chase_start_kind_invalid");
    }
    if (d.startKind == 0) {
        const auto* sa = v.find("start_addr");
        const auto* os = v.find("owner_slot");
        const auto* eo = v.find("expected_owner");
        const auto* sp = v.find("span");
        if (!sa || !os || !eo || !sp) throw Error("chase_heap_fields_required");
        d.startAddrOrRva = u64OrBind(sa);
        d.ownerSlot = u64OrBind(os);
        d.expectedOwner = u64OrBind(eo);
        const uint64_t sp64 = sp->asU64();
        if (!sp64 || sp64 > kMaxOwnerSpan) throw Error("chase_span_invalid");
        d.startSpan = static_cast<uint32_t>(sp64);
    } else {
        const auto* rva = v.find("rva");
        if (!rva) throw Error("chase_rva_required");
        d.startAddrOrRva = rva->asU64();
    }
    if (const auto* mh = v.find("max_hops")) {
        const uint64_t m = mh->asU64();
        if (!m || m > 64) throw Error("chase_max_hops_invalid");
        d.maxHops = static_cast<uint16_t>(m);
    } else throw Error("chase_max_hops_invalid");
    if (const auto* sa = v.find("stop_addr")) d.stopAddr = u64OrBind(sa);
    if (const auto* rp = v.find("repeat")) d.repeat = rp->asBool();
    if (const auto* sf = v.find("soft")) d.soft = sf->asBool();
    if (const auto* dr = v.find("double_read")) d.doubleRead = dr->asBool();
    if (const auto* au = v.find("allow_unaligned")) d.allowUnaligned = au->asBool();
    const auto* stepsArr = v.find("steps");
    if (!stepsArr || stepsArr->type != JsonVal::Type::Arr || stepsArr->arr.empty() || stepsArr->arr.size() > 64)
        throw Error("chase_steps_invalid");
    for (const auto& sv : stepsArr->arr) {
        if (sv.type != JsonVal::Type::Obj) throw Error("chase_steps_invalid");
        ChaseStepDesc st;
        if (const auto* no = sv.find("next_off")) {
            const uint64_t n64 = no->asU64();
            if (n64 != 0xFFFFFFFFULL && n64 > 65536ULL) throw Error("chase_next_off_invalid");
            st.nextOff = static_cast<uint32_t>(n64);
        }
        if (const auto* pm = sv.find("ptr_mask")) st.ptrMask = pm->asU64();
        if (const auto* ps = sv.find("ptr_shift")) {
            const uint64_t sh = ps->asU64();
            if (sh > 63) throw Error("chase_ptr_shift_invalid");
            st.ptrShift = static_cast<uint8_t>(sh);
        }
        if (const auto* sp = sv.find("span")) {
            const uint64_t sp64 = sp->asU64();
            if (sp64 < 8 || sp64 > kMaxOwnerSpan) throw Error("chase_span_invalid");
            st.span = static_cast<uint32_t>(sp64);
        } else throw Error("chase_span_invalid");
        if (const auto* vt = sv.find("expected_vtable_rva")) st.expectedVtableRva = vt->asU64();
        if (const auto* bo = sv.find("backlink_off")) {
            const uint64_t b64 = bo->asU64();
            if (b64 != 0xFFFFFFFFULL && b64 > 65536ULL) throw Error("chase_backlink_invalid");
            st.backlinkOff = static_cast<uint32_t>(b64);
        }
        if (const auto* bm = sv.find("backlink_mode")) {
            const auto ms = bm->asStr();
            if (ms == "none") st.backlinkMode = 0;
            else if (ms == "prev_node") st.backlinkMode = 1;
            else if (ms == "explicit_addr") st.backlinkMode = 2;
            else throw Error("chase_backlink_invalid");
        }
        if (const auto* ba = sv.find("backlink_addr")) st.backlinkAddr = u64OrBind(ba);
        if (const auto* isc = sv.find("index_scale")) {
            const uint64_t is64 = isc->asU64();
            if (is64 > 255) throw Error("chase_index_scale_invalid");
            st.indexScale = static_cast<uint8_t>(is64);
        }
        if (const auto* caps = sv.find("captures")) {
            if (caps->type != JsonVal::Type::Arr || caps->arr.size() > 16) throw Error("chase_captures_invalid");
            for (const auto& cv : caps->arr) {
                if (cv.type != JsonVal::Type::Arr || cv.arr.size() != 2) throw Error("chase_captures_invalid");
                const uint64_t off = cv.arr[0].asU64();
                const uint64_t sz = cv.arr[1].asU64();
                if (!sz || sz > kMaxReadSize || off > kMaxOwnerSpan) throw Error("chase_captures_invalid");
                st.captures.emplace_back(static_cast<uint32_t>(off), static_cast<uint32_t>(sz));
            }
        }
        d.steps.push_back(std::move(st));
    }
    return d;
}
ChaseResult executeChase(HANDLE process, const ChaseDesc& d, uint64_t base, uint64_t imageSize,
                         PacketScope& packet, const std::function<void()>& alive) {
    if (!packet.active) throw Error("chase_requires_active_packet");
    if (d.soft && !packet.fastMode) throw Error("chase_soft_requires_fast_mode");
    if (!d.doubleRead && !packet.fastMode) throw Error("single_read_requires_fast_mode");
    if (d.startKind > 1) throw Error("chase_start_kind_invalid");
    if (!d.maxHops || d.maxHops > 64) throw Error("chase_max_hops_invalid");
    if (d.steps.empty() || d.steps.size() > 64) throw Error("chase_steps_invalid");
    if (d.repeat && d.steps.size() != 1) throw Error("chase_repeat_requires_one_step");
    size_t totalConfiguredCap = 0;
    for (const auto& st : d.steps) {
        if (st.span < 8 || st.span > kMaxOwnerSpan) throw Error("chase_span_invalid");
        if (st.nextOff != 0xFFFFFFFFU && st.nextOff > 65536U) throw Error("chase_next_off_invalid");
        if (st.ptrShift >= 64) throw Error("chase_ptr_shift_invalid");
        if (st.backlinkOff != 0xFFFFFFFFU && (st.backlinkOff + 8ULL > st.span || st.backlinkMode == 0))
            throw Error("chase_backlink_invalid");
        for (const auto& cap : st.captures) {
            if (!cap.second || cap.second > kMaxReadSize || static_cast<uint64_t>(cap.first) + cap.second > st.span)
                throw Error("chase_captures_invalid");
            if (!d.doubleRead && (st.nextOff != 0xFFFFFFFFU || cap.second > 64))
                throw Error("single_read_size_exceeds_64");
            totalConfiguredCap += cap.second;
            if (totalConfiguredCap > 65536) throw Error("chase_captures_exceed_65536");
        }
    }
    if (d.startKind == 0) {
        if (!d.startAddrOrRva || !d.ownerSlot || !d.expectedOwner || d.startSpan < 8 || d.startSpan > kMaxOwnerSpan
            || d.startAddrOrRva < d.expectedOwner || d.startAddrOrRva - d.expectedOwner > d.startSpan
            || d.startSpan - (d.startAddrOrRva - d.expectedOwner) < 8)
            throw Error("absolute_read_requires_bounded_owner_anchor");
    } else {
        if (d.startAddrOrRva >= imageSize || imageSize - d.startAddrOrRva < 8)
            throw Error("rva_outside_main_image");
    }

    auto readDoubleChecked = [&](uint64_t addr, size_t sz, uint64_t slot, uint64_t expectedOwner, bool checkOwnerSlot, bool singleReadNow, std::vector<unsigned char>& out) {
        out.resize(sz);
        std::vector<unsigned char> second(sz);
        if (singleReadNow) {
            if (checkOwnerSlot) {
                uint64_t ownVal = 0;
                readInto(process, slot, &ownVal, 8, alive);
                if (ownVal != expectedOwner) throw Error("owner_anchor_mismatch");
            }
            readInto(process, addr, out.data(), sz, alive);
            if (checkOwnerSlot) {
                uint64_t ownVal = 0;
                readInto(process, slot, &ownVal, 8, alive);
                if (ownVal != expectedOwner) throw Error("owner_anchor_mismatch");
            }
            return;
        }
        for (unsigned attempt = 0;; ++attempt) {
            if (checkOwnerSlot) {
                uint64_t ownVal = 0;
                readInto(process, slot, &ownVal, 8, alive);
                if (ownVal != expectedOwner) throw Error("owner_anchor_mismatch");
            }
            readInto(process, addr, out.data(), sz, alive);
            if (checkOwnerSlot) {
                uint64_t ownVal = 0;
                readInto(process, slot, &ownVal, 8, alive);
                if (ownVal != expectedOwner) throw Error("owner_anchor_mismatch");
            }
            readInto(process, addr, second.data(), sz, alive);
            if (checkOwnerSlot) {
                uint64_t ownVal = 0;
                readInto(process, slot, &ownVal, 8, alive);
                if (ownVal != expectedOwner) throw Error("owner_anchor_mismatch");
            }
            if (std::memcmp(out.data(), second.data(), sz) == 0) break;
            if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds)
                throw differentReads("chase", addr, out, second, false);
        }
    };

    ChaseResult res;
    res.stopReason = "max_hops";
    std::array<uint64_t, 64> visited{};
    size_t visitedCount = 0;
    size_t totalCapturedBytes = 0;

    uint64_t cur = 0;
    uint64_t curOwnerSlot = 0;
    uint64_t curExpectedOwner = 0;
    uint64_t prevNode = 0;
    bool curIsModule = false;
    bool hasPrevU64 = false;
    uint64_t prevU64 = 0;

    const uint64_t qpcStart = qpcNowNs();
    if (d.startKind == 0) {
        packet.anchor(process, d.ownerSlot, d.expectedOwner);
        uint64_t ownVal = 0;
        readInto(process, d.ownerSlot, &ownVal, 8, alive);
        if (ownVal != d.expectedOwner) throw Error("owner_anchor_mismatch");
        cur = d.startAddrOrRva;
        curOwnerSlot = d.ownerSlot;
        curExpectedOwner = d.expectedOwner;
        curIsModule = false;
    } else {
        cur = base + d.startAddrOrRva;
        curOwnerSlot = 0;
        curExpectedOwner = 0;
        curIsModule = true;
    }

    const uint16_t loopLimit = d.repeat ? d.maxHops : static_cast<uint16_t>(std::min<size_t>(d.maxHops, d.steps.size()));
    for (uint16_t hop = 0; hop < loopLimit; ++hop) {
        packet.checkTime();
        alive();
        const auto& st = d.repeat ? d.steps[0] : d.steps[hop];
        if (cur == d.stopAddr && (hop > 0 || d.stopAddr != 0)) {
            res.stopReason = "stop_addr";
            break;
        }
        if (cur == 0) {
            res.stopReason = "null_ptr";
            break;
        }
        if (!curIsModule && !isPlausibleUserPtr(cur, d.allowUnaligned)) {
            if (d.soft) { res.stopReason = "read_error"; break; }
            throw Error("chase_invalid_pointer");
        }
        bool cycle = false;
        for (size_t v = 0; v < visitedCount; ++v) {
            if (visited[v] == cur) { cycle = true; break; }
        }
        if (cycle) {
            res.stopReason = "cycle";
            break;
        }
        visited[visitedCount++] = cur;

        try {
            if (st.expectedVtableRva != 0) {
                if (st.expectedVtableRva >= imageSize || imageSize - st.expectedVtableRva < 8)
                    throw Error("object_vtable_rva_outside_image");
                const uint64_t expectedVt = base + st.expectedVtableRva;
                packet.ensure(process, cur, 8, "chase_vtable");
                uint64_t actualVt = 0;
                readInto(process, cur, &actualVt, 8, alive);
                if (actualVt != expectedVt) throw Error("object_vtable_mismatch");
                packet.anchor(process, cur, expectedVt);
            }
            if (st.backlinkOff != 0xFFFFFFFFU && st.backlinkMode != 0) {
                const uint64_t expectedBacklink = (st.backlinkMode == 1) ? prevNode : st.backlinkAddr;
                packet.ensure(process, cur + st.backlinkOff, 8, "chase_backlink");
                std::vector<unsigned char> blBuf;
                readDoubleChecked(cur + st.backlinkOff, 8, curOwnerSlot, curExpectedOwner, !curIsModule, false, blBuf);
                uint64_t observedBl = 0;
                std::memcpy(&observedBl, blBuf.data(), 8);
                if (observedBl != expectedBacklink) throw Error("chase_backlink_mismatch");
            }
            ChaseHopOut hopOut;
            hopOut.addr = cur;
            hopOut.ownerSlot = curOwnerSlot;
            hopOut.captures.reserve(st.captures.size());
            bool nextPrevU64Valid = false;
            uint64_t nextPrevU64 = 0;
            for (const auto& cap : st.captures) {
                if (totalCapturedBytes + cap.second > 65536) throw Error("chase_captures_exceed_65536");
                const uint64_t capAddr = cur + cap.first;
                if (curIsModule) {
                    if (capAddr < base || capAddr > base + imageSize || cap.second > (base + imageSize) - capAddr)
                        throw Error("rva_outside_main_image");
                    packet.ensure(process, capAddr, cap.second, "module");
                    packet.checkRecordedPages(capAddr, cap.second,
                        [base](const Region& r) { return r.type == MEM_IMAGE && r.allocation == base; },
                        "rva_mapping_not_main_image");
                } else {
                    packet.ensure(process, capAddr, cap.second, "chase_capture");
                }
                const bool useSingle = (!d.doubleRead && st.nextOff == 0xFFFFFFFFU && cap.second <= 64);
                if (useSingle) res.singleReadUsed = true;
                std::vector<unsigned char> capBuf;
                readDoubleChecked(capAddr, cap.second, curOwnerSlot, curExpectedOwner, !curIsModule, useSingle, capBuf);
                if (cap.second == 8) {
                    std::memcpy(&nextPrevU64, capBuf.data(), 8);
                    nextPrevU64Valid = true;
                } else if (cap.second == 4) {
                    uint32_t v32 = 0;
                    std::memcpy(&v32, capBuf.data(), 4);
                    nextPrevU64 = v32;
                    nextPrevU64Valid = true;
                }
                totalCapturedBytes += cap.second;
                hopOut.captures.push_back(std::move(capBuf));
            }
            res.hops.push_back(std::move(hopOut));

            if (st.nextOff == 0xFFFFFFFFU) {
                hasPrevU64 = nextPrevU64Valid;
                prevU64 = nextPrevU64;
                res.stopReason = "completed";
                break;
            }
            uint64_t slotAddr = 0;
            if (st.indexScale == 0) {
                if (static_cast<uint64_t>(st.nextOff) + 8ULL > st.span)
                    throw Error("chase_next_off_exceeds_span");
                slotAddr = cur + st.nextOff;
            } else {
                if (!hasPrevU64) throw Error("chase_index_missing_capture");
                if (st.span < 8 || st.nextOff > st.span - 8) throw Error("chase_index_bounds_invalid");
                const uint64_t maxIdx = (st.span - 8ULL - st.nextOff) / st.indexScale;
                if (prevU64 > maxIdx) throw Error("chase_index_out_of_bounds");
                slotAddr = cur + st.nextOff + prevU64 * st.indexScale;
            }
            hasPrevU64 = nextPrevU64Valid;
            prevU64 = nextPrevU64;
            if (curIsModule) {
                if (slotAddr < base || slotAddr > base + imageSize || 8ULL > (base + imageSize) - slotAddr)
                    throw Error("rva_outside_main_image");
                packet.ensure(process, slotAddr, 8, "module");
                packet.checkRecordedPages(slotAddr, 8,
                    [base](const Region& r) { return r.type == MEM_IMAGE && r.allocation == base; },
                    "rva_mapping_not_main_image");
            } else {
                packet.ensure(process, slotAddr, 8, "chase_next");
            }
            std::vector<unsigned char> nextBuf;
            readDoubleChecked(slotAddr, 8, curOwnerSlot, curExpectedOwner, !curIsModule, false, nextBuf);
            uint64_t rawNext = 0;
            std::memcpy(&rawNext, nextBuf.data(), 8);
            const uint64_t nextPtr = (rawNext & st.ptrMask) >> st.ptrShift;
            if (nextPtr == d.stopAddr && d.stopAddr != 0) {
                res.stopReason = "stop_addr";
                break;
            }
            if (nextPtr == 0) {
                res.stopReason = "null_ptr";
                break;
            }
            if (!isPlausibleUserPtr(nextPtr, d.allowUnaligned)) {
                if (d.soft) { res.stopReason = "read_error"; break; }
                throw Error("chase_invalid_pointer");
            }
            packet.anchor(process, slotAddr, rawNext);
            prevNode = cur;
            cur = nextPtr;
            curOwnerSlot = slotAddr;
            curExpectedOwner = rawNext;
            curIsModule = false;
        } catch (const Error& hopErr) {
            const std::string_view reason(hopErr.what());
            if (!d.soft) throw;
            if (reason == "object_vtable_mismatch") { res.stopReason = "vtable_mismatch"; break; }
            if (reason == "chase_backlink_mismatch") { res.stopReason = "backlink_mismatch"; break; }
            if (reason == "read_failed_or_partial" || reason == "range_not_readable"
                || reason == "unstable_double_read" || reason == "owner_anchor_mismatch"
                || reason == "chase_invalid_pointer" || reason == "chase_index_out_of_bounds") {
                res.stopReason = "read_error";
                break;
            }
            throw;
        }
    }
    const uint64_t qpcEnd = qpcNowNs();
    res.captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
    return res;
}
void encodeChaseBinary(const ChaseResult& res, BinWriter& w) {
    w.str16(res.stopReason);
    w.u16(static_cast<uint16_t>(res.hops.size()));
    for (const auto& h : res.hops) {
        w.u64(h.addr);
        w.u64(h.ownerSlot);
        w.u16(static_cast<uint16_t>(h.captures.size()));
        for (const auto& cap : h.captures) {
            w.u32(static_cast<uint32_t>(cap.size()));
            w.raw(cap.data(), cap.size());
        }
    }
}
void appendChaseJsonBody(const ChaseResult& res, std::string& out) {
    out += "\"stop_reason\":";
    out += quote(res.stopReason);
    out += ",\"capture_window_ns\":";
    out += std::to_string(res.captureWindowNs);
    if (res.singleReadUsed) {
        out += ",\"single_read\":true,\"double_read_equal\":false,\"torn_read_possible\":true";
    } else {
        out += ",\"double_read_equal\":true";
    }
    out += ",\"hops\":[";
    for (size_t i = 0; i < res.hops.size(); ++i) {
        if (i) out += ',';
        const auto& h = res.hops[i];
        out += "{\"addr\":\"";
        appendHexU64(out, h.addr);
        out += "\",\"owner_slot\":\"";
        appendHexU64(out, h.ownerSlot);
        out += "\",\"captures\":[";
        for (size_t c = 0; c < h.captures.size(); ++c) {
            if (c) out += ',';
            out += '"';
            appendBytesHex(out, h.captures[c].data(), h.captures[c].size());
            out += '"';
        }
        out += "]}";
    }
    out += ']';
}

struct WalkListDesc {
    uint64_t headAddr = 0;
    uint64_t ownerSlot = 0;
    uint64_t expectedOwner = 0;
    uint32_t span = 8;
    uint64_t sentinel = 0;
    uint32_t nextOff = 0;
    uint32_t prevOff = 0xFFFFFFFFU;
    uint32_t nodeReadSize = 8;
    uint32_t nodeSpan = 8;
    uint32_t maxNodes = 256;
    uint32_t maxTotalBytes = 262144;
    uint8_t anchorMode = 0;
    bool hasFilter = false;
    uint32_t filterOff = 0;
    uint64_t filterMask = 0;
    uint64_t filterEq = 0;
    bool filterIsRva = false;
    uint8_t filterMode = 0;
    std::vector<std::pair<uint32_t, uint32_t>> extractRanges;
};
struct WalkNodeOut {
    uint64_t addr = 0;
    uint64_t ownerSlot = 0;
    uint64_t next = 0;
    std::vector<unsigned char> data;
};
struct WalkListResult {
    uint32_t visitedCount = 0;
    uint32_t emittedCount = 0;
    std::string stopReason;
    bool truncated = false;
    std::string anchorModeStr;
    uint64_t captureWindowNs = 0;
    std::vector<WalkNodeOut> nodes;
};

WalkListDesc parseWalkListBinary(BinReader& r) {
    WalkListDesc d;
    d.headAddr = r.u64();
    d.ownerSlot = r.u64();
    d.expectedOwner = r.u64();
    d.span = r.u32();
    d.sentinel = r.u64();
    d.nextOff = r.u32();
    d.prevOff = r.u32();
    d.nodeReadSize = r.u32();
    d.nodeSpan = r.u32();
    d.maxNodes = r.u32();
    d.maxTotalBytes = r.u32();
    d.anchorMode = r.u8();
    d.hasFilter = r.u8() != 0;
    d.filterOff = r.u32();
    d.filterMask = r.u64();
    d.filterEq = r.u64();
    d.filterIsRva = r.u8() != 0;
    d.filterMode = r.u8();
    const uint16_t nExtract = r.u16();
    if (nExtract > 16) throw Error("walk_list_extract_invalid");
    d.extractRanges.resize(nExtract);
    for (uint16_t i = 0; i < nExtract; ++i) {
        const uint32_t off = r.u32();
        const uint32_t sz = r.u32();
        d.extractRanges[i] = {off, sz};
    }
    return d;
}
WalkListDesc parseWalkListJson(const JsonVal& v, bool allowBindings = false) {
    if (v.type != JsonVal::Type::Obj) throw Error("walk_list_invalid_json");
    WalkListDesc d;
    const auto reqU32 = [&](std::string_view k, const char* err) -> uint32_t {
        const auto* f = v.find(k);
        if (!f) throw Error("walk_list_missing_field");
        const uint64_t val = f->asU64();
        if (val > 0xFFFFFFFFULL) throw Error(err);
        return static_cast<uint32_t>(val);
    };
    const auto optU32 = [&](const JsonVal& obj, std::string_view k, uint32_t defVal, const char* err) -> uint32_t {
        const auto* f = obj.find(k);
        if (!f) return defVal;
        const uint64_t val = f->asU64();
        if (val > 0xFFFFFFFFULL) throw Error(err);
        return static_cast<uint32_t>(val);
    };
    const auto reqU64OrBind = [&](std::string_view k) -> uint64_t {
        const auto* f = v.find(k);
        if (!f) throw Error("walk_list_missing_field");
        if (allowBindings && f->type == JsonVal::Type::Obj) return 0ULL;
        return f->asU64();
    };
    d.headAddr = reqU64OrBind("head_addr");
    d.ownerSlot = reqU64OrBind("owner_slot");
    d.expectedOwner = reqU64OrBind("expected_owner");
    const uint32_t sp = reqU32("span", "walk_list_span_invalid");
    if (!sp || sp > kMaxOwnerSpan) throw Error("walk_list_span_invalid");
    d.span = sp;
    if (const auto* s = v.find("sentinel")) d.sentinel = (allowBindings && s->type == JsonVal::Type::Obj) ? 0ULL : s->asU64();
    d.nextOff = reqU32("next_off", "walk_list_next_off_invalid");
    d.prevOff = optU32(v, "prev_off", 0xFFFFFFFFU, "walk_list_prev_off_invalid");
    d.nodeReadSize = reqU32("node_read_size", "walk_list_node_size_invalid");
    d.nodeSpan = reqU32("node_span", "walk_list_node_size_invalid");
    d.maxNodes = optU32(v, "max_nodes", 256U, "walk_list_max_nodes_invalid");
    d.maxTotalBytes = optU32(v, "max_total_bytes", 262144U, "walk_list_max_total_bytes_invalid");
    if (const auto* am = v.find("anchor_mode")) {
        const auto s = am->asStr();
        if (s == "all") d.anchorMode = 0;
        else if (s == "head_only") d.anchorMode = 1;
        else throw Error("walk_list_anchor_mode_invalid");
    }
    if (const auto* fv = v.find("filter")) {
        if (fv->type != JsonVal::Type::Null) {
            if (fv->type != JsonVal::Type::Obj) throw Error("walk_list_filter_invalid");
            d.hasFilter = true;
            const auto* foff = fv->find("offset");
            if (!foff) throw Error("walk_list_filter_invalid");
            const uint64_t foff64 = foff->asU64();
            if (foff64 > 0xFFFFFFFFULL) throw Error("walk_list_filter_invalid");
            d.filterOff = static_cast<uint32_t>(foff64);
            d.filterMask = fv->find("mask") ? fv->find("mask")->asU64() : 0xFFFFFFFFFFFFFFFFULL;
            d.filterEq = fv->find("eq") ? fv->find("eq")->asU64() : 0ULL;
            d.filterIsRva = fv->find("is_rva") ? fv->find("is_rva")->asBool() : false;
            if (const auto* fm = fv->find("mode")) {
                const auto ms = fm->asStr();
                if (ms == "skip") d.filterMode = 0;
                else if (ms == "stop") d.filterMode = 1;
                else throw Error("walk_list_filter_invalid");
            }
        }
    }
    if (const auto* ex = v.find("extract_ranges")) {
        if (ex->type != JsonVal::Type::Arr || ex->arr.size() > 16) throw Error("walk_list_extract_invalid");
        for (const auto& rv : ex->arr) {
            if (rv.type != JsonVal::Type::Arr || rv.arr.size() != 2) throw Error("walk_list_extract_invalid");
            const uint64_t off64 = rv.arr[0].asU64();
            const uint64_t sz64 = rv.arr[1].asU64();
            if (off64 > 0xFFFFFFFFULL || sz64 > 0xFFFFFFFFULL) throw Error("walk_list_extract_invalid");
            d.extractRanges.emplace_back(static_cast<uint32_t>(off64), static_cast<uint32_t>(sz64));
        }
    }
    return d;
}
WalkListResult executeWalkList(HANDLE process, const WalkListDesc& d, uint64_t base, uint64_t imageSize,
                               PacketScope& packet, const std::function<void()>& alive, bool isBinaryMode) {
    if (!packet.active) throw Error("walk_list_requires_active_packet");
    if (d.anchorMode > 1) throw Error("walk_list_anchor_mode_invalid");
    if (!d.ownerSlot || !d.expectedOwner || !d.span || d.span > kMaxOwnerSpan)
        throw Error("absolute_read_requires_bounded_owner_anchor");
    if (d.headAddr != d.sentinel) {
        if (!d.headAddr || d.headAddr < d.expectedOwner || d.headAddr - d.expectedOwner > d.span)
            throw Error("absolute_read_requires_bounded_owner_anchor");
    }
    if (d.nodeReadSize < 8 || d.nodeReadSize > 4096 || d.nodeSpan < d.nodeReadSize || d.nodeSpan > kMaxOwnerSpan)
        throw Error("walk_list_node_size_invalid");
    if (static_cast<uint64_t>(d.nextOff) + 8ULL > d.nodeReadSize)
        throw Error("walk_list_next_off_invalid");
    if (d.prevOff != 0xFFFFFFFFU && static_cast<uint64_t>(d.prevOff) + 8ULL > d.nodeReadSize)
        throw Error("walk_list_prev_off_invalid");
    if (!d.maxNodes || d.maxNodes > 2048) throw Error("walk_list_max_nodes_invalid");
    const uint32_t maxAllowedBytes = isBinaryMode ? 2097152U : 262144U;
    if (!d.maxTotalBytes || d.maxTotalBytes > maxAllowedBytes)
        throw Error("walk_list_max_total_bytes_invalid");
    if (d.hasFilter) {
        if (static_cast<uint64_t>(d.filterOff) + 8ULL > d.nodeReadSize || d.filterMode > 1)
            throw Error("walk_list_filter_invalid");
        if (d.filterIsRva && d.filterEq >= imageSize)
            throw Error("rva_outside_main_image");
    }
    size_t emittedSize = d.nodeReadSize;
    if (!d.extractRanges.empty()) {
        emittedSize = 0;
        for (const auto& rg : d.extractRanges) {
            if (!rg.second || static_cast<uint64_t>(rg.first) + rg.second > d.nodeReadSize)
                throw Error("walk_list_extract_invalid");
            emittedSize += rg.second;
        }
    }

    WalkListResult res;
    res.anchorModeStr = (d.anchorMode == 1) ? "head_only" : "all";
    res.stopReason = "completed";
    std::unordered_set<uint64_t> visited;
    visited.reserve(std::min<size_t>(d.maxNodes, 256));
    std::vector<unsigned char> firstNode(d.nodeReadSize);
    std::vector<unsigned char> secondNode(d.nodeReadSize);

    packet.anchor(process, d.ownerSlot, d.expectedOwner);
    const uint64_t qpcStart = qpcNowNs();
    uint64_t curOwner = 0;
    readInto(process, d.ownerSlot, &curOwner, 8, alive);
    if (curOwner != d.expectedOwner) throw Error("owner_anchor_mismatch");

    uint64_t cur = d.headAddr;
    uint64_t curSlot = d.ownerSlot;
    uint64_t prevNode = 0;
    uint64_t totalEmittedBytes = 0;

    while (res.visitedCount < d.maxNodes) {
        packet.checkTime();
        alive();
        if (cur == d.sentinel) {
            res.stopReason = "sentinel";
            break;
        }
        if (!isPlausibleUserPtr(cur, false)) {
            res.stopReason = "invalid_pointer";
            break;
        }
        if (!visited.insert(cur).second) {
            res.stopReason = "cycle";
            break;
        }
        if (totalEmittedBytes + emittedSize > d.maxTotalBytes) {
            res.stopReason = "max_total_bytes";
            res.truncated = true;
            break;
        }
        packet.ensure(process, cur, d.nodeReadSize, "walk_list_node");
        const uint64_t expectedSlotVal = (res.visitedCount == 0) ? d.expectedOwner : cur;
        for (unsigned attempt = 0;; ++attempt) {
            if (attempt > 0 || res.visitedCount == 0) {
                uint64_t slotVal = 0;
                readInto(process, curSlot, &slotVal, 8, alive);
                if (slotVal != expectedSlotVal) throw Error("owner_anchor_mismatch");
            }
            readInto(process, cur, firstNode.data(), d.nodeReadSize, alive);
            if (attempt > 0) {
                uint64_t slotVal = 0;
                readInto(process, curSlot, &slotVal, 8, alive);
                if (slotVal != expectedSlotVal) throw Error("owner_anchor_mismatch");
            }
            readInto(process, cur, secondNode.data(), d.nodeReadSize, alive);
            uint64_t slotVal = 0;
            readInto(process, curSlot, &slotVal, 8, alive);
            if (slotVal != expectedSlotVal) throw Error("owner_anchor_mismatch");
            if (std::memcmp(firstNode.data(), secondNode.data(), d.nodeReadSize) == 0) break;
            if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds)
                throw differentReads("walk_list_node", cur, firstNode, secondNode, false);
        }
        if (d.prevOff != 0xFFFFFFFFU && res.visitedCount > 0) {
            uint64_t observedPrev = 0;
            std::memcpy(&observedPrev, firstNode.data() + d.prevOff, 8);
            if (observedPrev != prevNode) {
                res.stopReason = "backlink_mismatch";
                break;
            }
        }
        uint64_t nextPtr = 0;
        std::memcpy(&nextPtr, firstNode.data() + d.nextOff, 8);
        if (d.anchorMode == 0 && res.visitedCount > 0) {
            packet.anchor(process, curSlot, cur);
        }
        ++res.visitedCount;

        bool matched = true;
        if (d.hasFilter) {
            uint64_t fval = 0;
            std::memcpy(&fval, firstNode.data() + d.filterOff, 8);
            const uint64_t targetEq = d.filterIsRva ? (base + d.filterEq) : d.filterEq;
            matched = ((fval & d.filterMask) == targetEq);
        }
        if (!matched) {
            if (d.filterMode == 1) {
                res.stopReason = "filter_stop";
                break;
            }
            prevNode = cur;
            curSlot = cur + d.nextOff;
            cur = nextPtr;
            continue;
        }
        WalkNodeOut nodeOut;
        nodeOut.addr = cur;
        nodeOut.ownerSlot = curSlot;
        nodeOut.next = nextPtr;
        if (d.extractRanges.empty()) {
            nodeOut.data = firstNode;
        } else {
            nodeOut.data.reserve(emittedSize);
            for (const auto& rg : d.extractRanges) {
                nodeOut.data.insert(nodeOut.data.end(), firstNode.data() + rg.first, firstNode.data() + rg.first + rg.second);
            }
        }
        totalEmittedBytes += emittedSize;
        ++res.emittedCount;
        res.nodes.push_back(std::move(nodeOut));
        prevNode = cur;
        curSlot = cur + d.nextOff;
        cur = nextPtr;
    }
    if (res.visitedCount >= d.maxNodes && cur != d.sentinel && res.stopReason == "completed") {
        res.stopReason = "max_nodes";
        res.truncated = true;
    }
    const uint64_t qpcEnd = qpcNowNs();
    res.captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
    return res;
}
void encodeWalkListBinary(const WalkListResult& res, BinWriter& w) {
    w.u32(res.visitedCount);
    w.u32(res.emittedCount);
    w.str16(res.stopReason);
    w.str16(res.anchorModeStr);
    w.u32(static_cast<uint32_t>(res.nodes.size()));
    for (const auto& n : res.nodes) {
        w.u64(n.addr);
        w.u64(n.ownerSlot);
        w.u64(n.next);
        w.u32(static_cast<uint32_t>(n.data.size()));
        w.raw(n.data.data(), n.data.size());
    }
}
void appendWalkListJsonBody(const WalkListResult& res, std::string& out) {
    out += "\"visited_count\":";
    out += std::to_string(res.visitedCount);
    out += ",\"emitted_count\":";
    out += std::to_string(res.emittedCount);
    out += ",\"stop_reason\":";
    out += quote(res.stopReason);
    out += ",\"truncated\":";
    out += (res.truncated ? "true" : "false");
    out += ",\"anchor_mode\":";
    out += quote(res.anchorModeStr);
    out += ",\"capture_window_ns\":";
    out += std::to_string(res.captureWindowNs);
    out += ",\"double_read_equal\":true,\"nodes\":[";
    for (size_t i = 0; i < res.nodes.size(); ++i) {
        if (i) out += ',';
        const auto& n = res.nodes[i];
        out += "{\"addr\":\"";
        appendHexU64(out, n.addr);
        out += "\",\"owner_slot\":\"";
        appendHexU64(out, n.ownerSlot);
        out += "\",\"next\":\"";
        appendHexU64(out, n.next);
        out += "\",\"bytes_hex\":\"";
        appendBytesHex(out, n.data.data(), n.data.size());
        out += "\"}";
    }
    out += ']';
}

struct BundleBinding {
    uint16_t operandSlot = 0;
    uint16_t refOp = 0;
    uint16_t refItem = 0;
    uint32_t byteOff = 0;
    int64_t addSigned = 0;
};
uint64_t resolveBundleBinding(
    const BundleBinding& b,
    size_t currentOpIdx,
    const std::vector<std::vector<std::vector<unsigned char>>>& opOutputs) {
    if (b.refOp >= currentOpIdx) throw Error("bundle_binding_ref_out_of_order");
    const auto& items = opOutputs[b.refOp];
    if (b.refItem >= items.size()) throw Error("bundle_binding_item_out_of_range");
    const auto& blob = items[b.refItem];
    if (static_cast<uint64_t>(b.byteOff) + 8ULL > blob.size()) throw Error("bundle_binding_offset_out_of_range");
    uint64_t rawPtr = 0;
    std::memcpy(&rawPtr, blob.data() + b.byteOff, 8);
    uint64_t resolved = 0;
    if (b.addSigned >= 0) {
        const uint64_t uadd = static_cast<uint64_t>(b.addSigned);
        if (rawPtr > std::numeric_limits<uint64_t>::max() - uadd) throw Error("bundle_binding_overflow");
        resolved = rawPtr + uadd;
    } else {
        const uint64_t usub = static_cast<uint64_t>(-(b.addSigned + 1)) + 1ULL;
        if (rawPtr < usub) throw Error("bundle_binding_overflow");
        resolved = rawPtr - usub;
    }
    if (!isPlausibleUserPtr(resolved, true)) throw Error("bundle_binding_invalid_pointer");
    return resolved;
}

int serveReads(HANDLE process, const Options& o, HANDLE imageFile, const BY_HANDLE_FILE_INFORMATION& identity, uint64_t base, uint64_t imageSize, const std::function<void()>& alive) {
    emit("native_server_ready", "{\"protocol\":\"read address size ownerSlot expectedOwner span; read_single address size ownerSlot expectedOwner span (fast packet only, <=64B); read_batch [single=1] addr:size:slot:owner:span ... (packet only); read_batch_soft addr:size:slot:owner:span ... (fast packet only); object address vtableRva offset:size [offset:size ...]; object_batch [soft=1] addr:vtRva:off:sz[,off:sz...] ... (packet only); module rva size (packet only); module_batch rva:size ... (packet only); scan_vtable vtableRva [maxHits] [maxMs] [startAddress]; chase <json>; walk_list <json>; bundle <json>; binary 1; begin maxCommands maxElapsedMs; begin_fast maxCommands maxElapsedMs; end packetId; end_retry packetId; discard packetId; quit\",\"max_read_size\":65536,\"max_owner_span\":67108864,\"max_object_fields\":64,\"packet_protocol\":1,\"packet_fast_mode\":true,\"packet_end_retry\":true,\"packet_discard\":true,\"module_packet_reads\":true,\"read_batch_protocol\":1,\"max_batch_reads\":64,\"max_batch_bytes\":262144,\"max_packet_commands\":12000,\"max_packet_elapsed_ms\":300000,\"packet_requires_pipe\":true,\"identity_pinned\":true,\"vtable_scan_protocol\":1,\"vtable_scan_resume\":true,\"object_compact_hex\":true,\"object_batch_protocol\":1,\"object_batch_soft\":true,\"read_batch_soft_protocol\":1,\"read_single_protocol\":1,\"binary_protocol\":1,\"chase_protocol\":1,\"walk_list_protocol\":1,\"bundle_protocol\":1,\"runtime_semantics\":null}");
    uint64_t commandId = 0;
    uint64_t commandsServed = 0;
    PacketScope packet;
    ServerInput input;
    const auto pidStr = std::to_string(o.pid);
    const auto creationQuoted = quote(std::to_string(o.creation));
    const auto quotedSha = quote(o.sha);
    const auto baseHexQuoted = "\"" + fastHex(base) + "\"";
    const auto imageSizeStr = std::to_string(imageSize);
    const auto identityFields = "\"pid\":" + pidStr + ",\"creation_filetime\":" + creationQuoted + ",\"build_id\":" + quotedSha;
    const std::function<void()> checkedIdentity = [&]() {
        alive();
        if (!sameFile(identity, fileInfo(imageFile))) throw Error("image_file_identity_changed");
    };
    const auto anchorMismatchField = [](const Error& error) -> std::string {
        if (!error.anchorMismatch) return {};
        return ",\"anchor_mismatch\":{\"phase\":\"packet_end\",\"owner_slot\":" + quote(hex(error.anchorSlot))
            + ",\"expected_owner\":" + quote(hex(error.expectedAnchor))
            + ",\"observed_owner\":" + quote(hex(error.observedAnchor)) + "}";
    };
    std::string line;
    std::string payloadBuf;
    payloadBuf.reserve(65536);
    std::string emitBuf;
    emitBuf.reserve(65536);
    std::vector<unsigned char> firstReadBuf(kMaxReadSize);
    std::vector<unsigned char> secondReadBuf(kMaxReadSize);
    auto emitFast = [&](const char* kind, const std::string& payload, bool flush) {
        emitFastLine(emitBuf, kind, payload, flush);
    };
    auto switchToBinary = [&]() {
        emit("native_binary_ready", "{\"binary_protocol\":1,\"runtime_semantics\":null}", true);
        _setmode(_fileno(stdin), _O_BINARY);
        _setmode(_fileno(stdout), _O_BINARY);
        binaryOutputMode = true;
    };
    if (o.protocol == ProtocolMode::binary) {
        switchToBinary();
    }

    auto isFastRecoverableReason = [](const std::string& reason, bool cmdRecvd) -> bool {
        return reason == "owner_anchor_mismatch"
            || reason == "object_vtable_mismatch"
            || reason == "unstable_double_read"
            || reason == "packet_anchor_changed"
            || reason == "read_failed_or_partial"
            || reason == "bundle_binding_invalid_pointer"
            || reason == "bundle_binding_overflow"
            || reason == "chase_invalid_pointer"
            || reason == "chase_backlink_mismatch"
            || reason == "chase_index_out_of_bounds"
            || (cmdRecvd && reason == "packet_time_limit_exceeded");
    };

    auto runDataSubOp = [&](
        uint16_t op,
        uint16_t flags,
        BinReader& r,
        const std::vector<BundleBinding>* bindings,
        size_t opIdx,
        const std::vector<std::vector<std::vector<unsigned char>>>* opOutputs,
        std::vector<std::vector<unsigned char>>* outCaptured,
        BinWriter& outBin,
        uint32_t& outMeta,
        uint64_t& outCapNs,
        std::string* outJson) -> void
    {
        auto findBinding = [&](uint16_t slot, uint64_t fallback) -> uint64_t {
            if (!bindings) return fallback;
            for (const auto& b : *bindings) {
                if (b.operandSlot == slot) return resolveBundleBinding(b, opIdx, *opOutputs);
            }
            return fallback;
        };
        outMeta = packet.fastMode ? BinMeta::Fast : 0U;
        outCapNs = 0;

        if (op == BinOp::Read) {
            const bool singleRead = (flags & BinFlag::SingleRead) != 0;
            if (singleRead) {
                if (!packet.active) throw Error("single_read_requires_active_packet");
                if (!packet.fastMode) throw Error("single_read_requires_fast_mode");
            }
            const uint64_t rawAddr = r.u64();
            const uint32_t sz32 = r.u32();
            const uint64_t rawSlot = r.u64();
            const uint64_t rawOwner = r.u64();
            const uint32_t span32 = r.u32();
            r.ensureEnd();
            const uint64_t address = findBinding(0, rawAddr);
            const uint64_t slot = findBinding(1, rawSlot);
            const uint64_t owner = findBinding(2, rawOwner);
            if (!sz32 || sz32 > kMaxReadSize) throw Error("read_size_must_be_1_to_65536");
            if (singleRead && sz32 > 64) throw Error("single_read_size_exceeds_64");
            if (!address || !slot || !owner || !span32 || span32 > kMaxOwnerSpan || address < owner || address - owner > span32 || sz32 > span32 - (address - owner))
                throw Error("absolute_read_requires_bounded_owner_anchor");
            if (address > std::numeric_limits<uint64_t>::max() - sz32) throw Error("invalid_read_range");
            std::vector<Region> mapping;
            if (packet.active) {
                packet.anchor(process, slot, owner);
                packet.ensure(process, address, sz32, "data");
            } else {
                mapping = regions(process, slot, 8);
                if (!covered(mapping, address, sz32)) {
                    for (const auto& reg : regions(process, address, sz32))
                        if (std::find(mapping.begin(), mapping.end(), reg) == mapping.end()) mapping.push_back(reg);
                }
            }
            auto checkOwn = [&]() {
                uint64_t current = 0;
                readInto(process, slot, &current, sizeof(current), alive);
                if (current != owner) throw Error("owner_anchor_mismatch");
            };
            unsigned char* const fBuf = firstReadBuf.data();
            unsigned char* const sBuf = secondReadBuf.data();
            const uint64_t qpcStart = qpcNowNs();
            if (singleRead) {
                checkOwn();
                readInto(process, address, fBuf, sz32, alive);
                checkOwn();
            } else {
                for (unsigned attempt = 0;; ++attempt) {
                    checkOwn();
                    readInto(process, address, fBuf, sz32, alive);
                    checkOwn();
                    readInto(process, address, sBuf, sz32, alive);
                    checkOwn();
                    if (std::memcmp(fBuf, sBuf, sz32) == 0) break;
                    if (!packet.active || attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                        std::vector<unsigned char> fv(fBuf, fBuf + sz32);
                        std::vector<unsigned char> sv(sBuf, sBuf + sz32);
                        throw differentReads("data", address, fv, sv);
                    }
                }
            }
            const uint64_t qpcEnd = qpcNowNs();
            outCapNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
            if (!packet.active) {
                alive();
                revalidateRegions(process, mapping, "served_after_sample");
                if (!sameFile(identity, fileInfo(imageFile))) throw Error("image_file_identity_changed");
            }
            packet.checkTime();
            outMeta |= BinMeta::OwnerAnchorChecked;
            if (singleRead) outMeta |= BinMeta::SingleRead | BinMeta::TornPossible;
            else outMeta |= BinMeta::DoubleReadEqual;
            outBin.u64(address);
            outBin.u32(sz32);
            outBin.u64(slot);
            outBin.u64(owner);
            outBin.raw(fBuf, sz32);
            if (outCaptured) {
                outCaptured->emplace_back(fBuf, fBuf + sz32);
            }
            if (outJson) {
                *outJson += singleRead ? "{\"op\":\"read_single\",\"address\":\"" : "{\"op\":\"read\",\"address\":\"";
                appendHexU64(*outJson, address);
                *outJson += "\",\"size\":";
                *outJson += std::to_string(sz32);
                *outJson += ",\"capture_window_ns\":";
                *outJson += std::to_string(outCapNs);
                *outJson += ",\"bytes_hex\":\"";
                appendBytesHex(*outJson, fBuf, sz32);
                *outJson += singleRead ? "\",\"single_read\":true,\"double_read_equal\":false,\"torn_read_possible\":true}" : "\",\"double_read_equal\":true}";
            }
            return;
        }

        if (op == BinOp::ReadBatch) {
            if (!packet.active) throw Error("read_batch_requires_active_packet");
            const bool soft = (flags & BinFlag::Soft) != 0;
            const bool singleRead = (flags & BinFlag::SingleRead) != 0;
            if (soft && singleRead) throw Error("read_batch_invalid_option");
            if (soft && !packet.fastMode) throw Error("read_batch_soft_requires_fast_mode");
            if (singleRead && !packet.fastMode) throw Error("single_read_requires_fast_mode");
            const uint16_t cnt = r.u16();
            if (!cnt || cnt > 64) throw Error(cnt ? "batch_count_exceeds_64" : "read_batch_requires_items");
            struct BReadReq { uint64_t address, slot, owner, span; size_t size, outOff, ownerIdx; };
            std::array<BReadReq, 64> reqs{};
            std::array<std::pair<uint64_t, uint64_t>, 64> uniqueOwners{};
            size_t uniqueCount = 0;
            size_t totalBytes = 0;
            for (uint16_t i = 0; i < cnt; ++i) {
                const uint64_t a = findBinding(static_cast<uint16_t>(i * 3U + 0U), r.u64());
                const uint32_t sz = r.u32();
                const uint64_t sl = findBinding(static_cast<uint16_t>(i * 3U + 1U), r.u64());
                const uint64_t ow = findBinding(static_cast<uint16_t>(i * 3U + 2U), r.u64());
                const uint32_t sp = r.u32();
                if (!sz || sz > kMaxReadSize) throw Error("read_size_must_be_1_to_65536");
                if (singleRead && sz > 64) throw Error("single_read_size_exceeds_64");
                if (!a || !sl || !ow || !sp || sp > kMaxOwnerSpan || a < ow || a - ow > sp || sz > sp - (a - ow))
                    throw Error("absolute_read_requires_bounded_owner_anchor");
                if (a > std::numeric_limits<uint64_t>::max() - sz) throw Error("invalid_read_range");
                if (totalBytes + sz > kMaxBatchBytes) throw Error("batch_bytes_exceeds_262144");
                const auto opair = std::make_pair(sl, ow);
                size_t oIdx = uniqueCount;
                for (size_t u = 0; u < uniqueCount; ++u) {
                    if (uniqueOwners[u] == opair) { oIdx = u; break; }
                }
                if (oIdx == uniqueCount) uniqueOwners[uniqueCount++] = opair;
                reqs[i] = {a, sl, ow, sp, sz, totalBytes, oIdx};
                totalBytes += sz;
            }
            r.ensureEnd();
            std::vector<unsigned char> batchBytes(totalBytes);
            unsigned char* const fBuf = firstReadBuf.data();
            unsigned char* const sBuf = secondReadBuf.data();
            outMeta |= BinMeta::Batch | BinMeta::OwnerAnchorChecked;
            if (singleRead) outMeta |= BinMeta::SingleRead | BinMeta::TornPossible;
            else outMeta |= BinMeta::DoubleReadEqual;

            if (soft) {
                outMeta |= BinMeta::Soft;
                std::array<bool, 64> ownerOk{};
                std::array<const char*, 64> ownerErr{};
                std::array<bool, 64> itemOk{};
                std::array<std::string, 64> itemErr{};
                for (size_t u = 0; u < uniqueCount; ++u) ownerOk[u] = true;
                const uint64_t qpcStart = qpcNowNs();
                for (size_t u = 0; u < uniqueCount; ++u) {
                    packet.checkTime();
                    try {
                        uint64_t curOwn = 0;
                        readInto(process, uniqueOwners[u].first, &curOwn, 8, alive);
                        if (curOwn != uniqueOwners[u].second) { ownerOk[u] = false; ownerErr[u] = "owner_anchor_mismatch"; }
                    } catch (const Error& oe) {
                        if (std::string_view(oe.what()) != "read_failed_or_partial") throw;
                        ownerOk[u] = false; ownerErr[u] = "read_failed_or_partial";
                    }
                }
                for (size_t i = 0; i < cnt; ++i) {
                    packet.checkTime();
                    const auto& rq = reqs[i];
                    if (!ownerOk[rq.ownerIdx]) { itemOk[i] = false; itemErr[i] = ownerErr[rq.ownerIdx]; continue; }
                    try {
                        for (unsigned attempt = 0;; ++attempt) {
                            if (attempt > 0) {
                                uint64_t curOwn = 0;
                                readInto(process, rq.slot, &curOwn, 8, alive);
                                if (curOwn != rq.owner) throw Error("owner_anchor_mismatch");
                            }
                            readInto(process, rq.address, fBuf, rq.size, alive);
                            if (attempt > 0) {
                                uint64_t curOwn = 0;
                                readInto(process, rq.slot, &curOwn, 8, alive);
                                if (curOwn != rq.owner) throw Error("owner_anchor_mismatch");
                            }
                            readInto(process, rq.address, sBuf, rq.size, alive);
                            if (attempt > 0) {
                                uint64_t curOwn = 0;
                                readInto(process, rq.slot, &curOwn, 8, alive);
                                if (curOwn != rq.owner) throw Error("owner_anchor_mismatch");
                            }
                            if (std::memcmp(fBuf, sBuf, rq.size) == 0) {
                                std::memcpy(batchBytes.data() + rq.outOff, fBuf, rq.size);
                                itemOk[i] = true;
                                break;
                            }
                            if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                                itemOk[i] = false; itemErr[i] = "unstable_double_read"; break;
                            }
                        }
                    } catch (const Error& ie) {
                        const std::string_view rs(ie.what());
                        if (rs == "owner_anchor_mismatch" || rs == "read_failed_or_partial" || rs == "range_not_readable") {
                            itemOk[i] = false; itemErr[i] = ie.what();
                        } else throw;
                    }
                }
                for (size_t u = 0; u < uniqueCount; ++u) {
                    bool anyOk = false;
                    for (size_t i = 0; i < cnt; ++i) if (reqs[i].ownerIdx == u && itemOk[i]) { anyOk = true; break; }
                    if (!anyOk) continue;
                    packet.checkTime();
                    try {
                        uint64_t curOwn = 0;
                        readInto(process, uniqueOwners[u].first, &curOwn, 8, alive);
                        if (curOwn != uniqueOwners[u].second) { ownerOk[u] = false; ownerErr[u] = "owner_anchor_mismatch"; }
                    } catch (const Error& oe) {
                        if (std::string_view(oe.what()) != "read_failed_or_partial") throw;
                        ownerOk[u] = false; ownerErr[u] = "read_failed_or_partial";
                    }
                    if (!ownerOk[u]) {
                        for (size_t i = 0; i < cnt; ++i) {
                            if (reqs[i].ownerIdx == u && itemOk[i]) { itemOk[i] = false; itemErr[i] = ownerErr[u]; }
                        }
                    }
                }
                const uint64_t qpcEnd = qpcNowNs();
                outCapNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
                for (size_t i = 0; i < cnt; ++i) {
                    if (!itemOk[i]) continue;
                    try { packet.anchor(process, reqs[i].slot, reqs[i].owner); }
                    catch (const Error& ae) {
                        if (std::string_view(ae.what()) != "packet_anchor_changed") throw;
                        itemOk[i] = false; itemErr[i] = "packet_anchor_changed";
                    }
                }
                packet.checkTime();
                outBin.u16(cnt);
                for (size_t i = 0; i < cnt; ++i) {
                    if (itemOk[i]) {
                        outBin.u8(1);
                        outBin.u32(static_cast<uint32_t>(reqs[i].size));
                        outBin.raw(batchBytes.data() + reqs[i].outOff, reqs[i].size);
                        if (outCaptured) outCaptured->emplace_back(batchBytes.data() + reqs[i].outOff, batchBytes.data() + reqs[i].outOff + reqs[i].size);
                    } else {
                        outBin.u8(0);
                        outBin.str16(itemErr[i].empty() ? "read_failed_or_partial" : itemErr[i]);
                        if (outCaptured) outCaptured->emplace_back();
                    }
                }
                if (outJson) {
                    *outJson += "{\"op\":\"read_batch_soft\",\"count\":";
                    *outJson += std::to_string(cnt);
                    *outJson += ",\"capture_window_ns\":";
                    *outJson += std::to_string(outCapNs);
                    *outJson += ",\"items\":[";
                    for (size_t i = 0; i < cnt; ++i) {
                        if (i) *outJson += ',';
                        if (itemOk[i]) {
                            *outJson += "{\"ok\":true,\"bytes_hex\":\"";
                            appendBytesHex(*outJson, batchBytes.data() + reqs[i].outOff, reqs[i].size);
                            *outJson += "\"}";
                        } else {
                            *outJson += "{\"ok\":false,\"error\":";
                            *outJson += quote(itemErr[i].empty() ? "read_failed_or_partial" : itemErr[i]);
                            *outJson += '}';
                        }
                    }
                    *outJson += "]}";
                }
                return;
            }

            for (size_t i = 0; i < cnt; ++i) {
                packet.anchor(process, reqs[i].slot, reqs[i].owner);
                packet.ensure(process, reqs[i].address, reqs[i].size, "data");
            }
            uint64_t qpcStart = 0;
            uint64_t qpcEnd = 0;
            if (packet.fastMode) {
                qpcStart = qpcNowNs();
                for (size_t u = 0; u < uniqueCount; ++u) {
                    uint64_t curOwn = 0;
                    readInto(process, uniqueOwners[u].first, &curOwn, 8, alive);
                    if (curOwn != uniqueOwners[u].second) throw Error("owner_anchor_mismatch");
                }
                for (size_t i = 0; i < cnt; ++i) {
                    const auto& rq = reqs[i];
                    if (singleRead) {
                        readInto(process, rq.address, fBuf, rq.size, alive);
                    } else {
                        for (unsigned attempt = 0;; ++attempt) {
                            if (attempt > 0) {
                                uint64_t curOwn = 0;
                                readInto(process, rq.slot, &curOwn, 8, alive);
                                if (curOwn != rq.owner) throw Error("owner_anchor_mismatch");
                            }
                            readInto(process, rq.address, fBuf, rq.size, alive);
                            if (attempt > 0) {
                                uint64_t curOwn = 0;
                                readInto(process, rq.slot, &curOwn, 8, alive);
                                if (curOwn != rq.owner) throw Error("owner_anchor_mismatch");
                            }
                            readInto(process, rq.address, sBuf, rq.size, alive);
                            if (attempt > 0) {
                                uint64_t curOwn = 0;
                                readInto(process, rq.slot, &curOwn, 8, alive);
                                if (curOwn != rq.owner) throw Error("owner_anchor_mismatch");
                            }
                            if (std::memcmp(fBuf, sBuf, rq.size) == 0) break;
                            if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                                std::vector<unsigned char> fv(fBuf, fBuf + rq.size);
                                std::vector<unsigned char> sv(sBuf, sBuf + rq.size);
                                throw differentReads("data", rq.address, fv, sv);
                            }
                        }
                    }
                    std::memcpy(batchBytes.data() + rq.outOff, fBuf, rq.size);
                }
                for (size_t u = 0; u < uniqueCount; ++u) {
                    uint64_t curOwn = 0;
                    readInto(process, uniqueOwners[u].first, &curOwn, 8, alive);
                    if (curOwn != uniqueOwners[u].second) throw Error("owner_anchor_mismatch");
                }
                qpcEnd = qpcNowNs();
            } else {
                qpcStart = qpcNowNs();
                for (size_t i = 0; i < cnt; ++i) {
                    const auto& rq = reqs[i];
                    auto checkO = [&]() {
                        uint64_t curOwn = 0;
                        readInto(process, rq.slot, &curOwn, 8, alive);
                        if (curOwn != rq.owner) throw Error("owner_anchor_mismatch");
                    };
                    for (unsigned attempt = 0;; ++attempt) {
                        checkO();
                        readInto(process, rq.address, fBuf, rq.size, alive);
                        checkO();
                        readInto(process, rq.address, sBuf, rq.size, alive);
                        checkO();
                        if (std::memcmp(fBuf, sBuf, rq.size) == 0) break;
                        if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                            std::vector<unsigned char> fv(fBuf, fBuf + rq.size);
                            std::vector<unsigned char> sv(sBuf, sBuf + rq.size);
                            throw differentReads("data", rq.address, fv, sv);
                        }
                    }
                    std::memcpy(batchBytes.data() + rq.outOff, fBuf, rq.size);
                }
                qpcEnd = qpcNowNs();
            }
            outCapNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
            packet.checkTime();
            outBin.u16(cnt);
            for (size_t i = 0; i < cnt; ++i) {
                outBin.u32(static_cast<uint32_t>(reqs[i].size));
                outBin.raw(batchBytes.data() + reqs[i].outOff, reqs[i].size);
                if (outCaptured) outCaptured->emplace_back(batchBytes.data() + reqs[i].outOff, batchBytes.data() + reqs[i].outOff + reqs[i].size);
            }
            if (outJson) {
                *outJson += "{\"op\":\"read_batch\",\"count\":";
                *outJson += std::to_string(cnt);
                *outJson += ",\"capture_window_ns\":";
                *outJson += std::to_string(outCapNs);
                *outJson += singleRead ? ",\"single_read\":true,\"double_read_equal\":false,\"torn_read_possible\":true,\"items\":[" : ",\"double_read_equal\":true,\"items\":[";
                for (size_t i = 0; i < cnt; ++i) {
                    if (i) *outJson += ',';
                    *outJson += '"';
                    appendBytesHex(*outJson, batchBytes.data() + reqs[i].outOff, reqs[i].size);
                    *outJson += '"';
                }
                *outJson += "]}";
            }
            return;
        }

        if (op == BinOp::Module) {
            if (!packet.active) throw Error("module_requires_active_packet");
            const bool isBatch = (flags & BinFlag::Batch) != 0;
            const uint16_t cnt = r.u16();
            if (!cnt || cnt > 64) throw Error(cnt ? "batch_count_exceeds_64" : "module_batch_requires_items");
            struct BModReq { uint64_t rva; size_t size, outOff; };
            std::array<BModReq, 64> reqs{};
            size_t totalBytes = 0;
            for (uint16_t i = 0; i < cnt; ++i) {
                const uint64_t rva = r.u64();
                const uint32_t sz = r.u32();
                if (!sz || sz > kMaxReadSize) throw Error("read_size_must_be_1_to_65536");
                if (rva >= imageSize || sz > imageSize - rva || base > std::numeric_limits<uint64_t>::max() - rva - sz)
                    throw Error("rva_outside_main_image");
                if (totalBytes + sz > kMaxBatchBytes) throw Error("batch_bytes_exceeds_262144");
                reqs[i] = {rva, sz, totalBytes};
                totalBytes += sz;
            }
            r.ensureEnd();
            std::vector<unsigned char> modBytes(totalBytes);
            unsigned char* const fBuf = firstReadBuf.data();
            unsigned char* const sBuf = secondReadBuf.data();
            uint64_t qpcStart = 0;
            for (uint16_t i = 0; i < cnt; ++i) {
                const uint64_t address = base + reqs[i].rva;
                const size_t readSize = reqs[i].size;
                packet.ensure(process, address, readSize, "module");
                packet.checkRecordedPages(address, readSize,
                    [base](const Region& reg) { return reg.type == MEM_IMAGE && reg.allocation == base; },
                    "rva_mapping_not_main_image");
                if (i == 0) qpcStart = qpcNowNs();
                for (unsigned attempt = 0;; ++attempt) {
                    readInto(process, address, fBuf, readSize, alive);
                    packet.checkTime();
                    readInto(process, address, sBuf, readSize, alive);
                    packet.checkTime();
                    if (std::memcmp(fBuf, sBuf, readSize) == 0) break;
                    if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                        std::vector<unsigned char> fv(fBuf, fBuf + readSize);
                        std::vector<unsigned char> sv(sBuf, sBuf + readSize);
                        throw differentReads("module", address, fv, sv);
                    }
                }
                std::memcpy(modBytes.data() + reqs[i].outOff, fBuf, readSize);
            }
            const uint64_t qpcEnd = qpcNowNs();
            outCapNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
            packet.checkTime();
            outMeta |= BinMeta::DoubleReadEqual;
            if (isBatch || cnt > 1) outMeta |= BinMeta::Batch;
            if (!packet.fastMode) outMeta |= BinMeta::MainImageVerified;
            outBin.u16(cnt);
            for (uint16_t i = 0; i < cnt; ++i) {
                outBin.u64(reqs[i].rva);
                outBin.u32(static_cast<uint32_t>(reqs[i].size));
                outBin.raw(modBytes.data() + reqs[i].outOff, reqs[i].size);
                if (outCaptured) outCaptured->emplace_back(modBytes.data() + reqs[i].outOff, modBytes.data() + reqs[i].outOff + reqs[i].size);
            }
            if (outJson) {
                if (isBatch || cnt > 1) {
                    *outJson += "{\"op\":\"module_batch\",\"count\":";
                    *outJson += std::to_string(cnt);
                    *outJson += ",\"capture_window_ns\":";
                    *outJson += std::to_string(outCapNs);
                    *outJson += ",\"main_image_mapping_verified\":";
                    *outJson += (packet.fastMode ? "false" : "true");
                    *outJson += ",\"items\":[";
                    for (uint16_t i = 0; i < cnt; ++i) {
                        if (i) *outJson += ',';
                        *outJson += '"';
                        appendBytesHex(*outJson, modBytes.data() + reqs[i].outOff, reqs[i].size);
                        *outJson += '"';
                    }
                    *outJson += "]}";
                } else {
                    *outJson += "{\"op\":\"module\",\"rva\":\"";
                    appendHexU64(*outJson, reqs[0].rva);
                    *outJson += "\",\"size\":";
                    *outJson += std::to_string(reqs[0].size);
                    *outJson += ",\"capture_window_ns\":";
                    *outJson += std::to_string(outCapNs);
                    *outJson += ",\"main_image_mapping_verified\":";
                    *outJson += (packet.fastMode ? "false" : "true");
                    *outJson += ",\"bytes_hex\":\"";
                    appendBytesHex(*outJson, modBytes.data() + reqs[0].outOff, reqs[0].size);
                    *outJson += "\"}";
                }
            }
            return;
        }

        if (op == BinOp::ObjectBatch) {
            const bool isBatch = (flags & BinFlag::Batch) != 0;
            const bool soft = (flags & BinFlag::Soft) != 0;
            if ((isBatch || soft) && !packet.active) throw Error("object_batch_requires_active_packet");
            if (soft && !packet.fastMode) throw Error("object_batch_soft_requires_fast_mode");
            const uint16_t cnt = r.u16();
            if (!cnt || cnt > 64) throw Error(cnt ? "batch_count_exceeds_64" : "object_batch_requires_items");
            struct BObjItem { uint64_t addr, vtRva; size_t fBegin, fCount, totalBytes; };
            std::array<BObjItem, 64> items{};
            std::array<std::pair<uint64_t, size_t>, 64> allFields{};
            size_t totalFieldsAll = 0;
            size_t totalBytesAll = 0;
            for (uint16_t i = 0; i < cnt; ++i) {
                const uint64_t addr = findBinding(i, r.u64());
                const uint64_t vtRva = r.u64();
                const uint16_t nFields = r.u16();
                if (!addr) throw Error("object_address_must_be_positive");
                if (!nFields || totalFieldsAll + nFields > 64) throw Error("field_range_invalid");
                const size_t fBegin = totalFieldsAll;
                size_t objBytes = 0;
                for (uint16_t f = 0; f < nFields; ++f) {
                    const uint32_t fOff = r.u32();
                    const uint32_t fSz = r.u32();
                    if (fOff > 1048576 || !fSz || fSz > 4096 || fOff + fSz > 1048576) throw Error("field_range_invalid");
                    if (addr > std::numeric_limits<uint64_t>::max() - fOff - fSz) throw Error("field_address_overflow");
                    objBytes += fSz;
                    if (objBytes > 4096) throw Error("object_snapshot_total_exceeds_4096");
                    totalBytesAll += fSz;
                    if (totalBytesAll > kMaxBatchBytes) throw Error("batch_bytes_exceeds_262144");
                    allFields[totalFieldsAll++] = {fOff, fSz};
                }
                items[i] = {addr, vtRva, fBegin, nFields, objBytes};
            }
            r.ensureEnd();
            if (!packet.active) throw Error("object_batch_requires_active_packet");
            outMeta |= BinMeta::VtableChecked | BinMeta::DoubleReadEqual;
            if (isBatch) outMeta |= BinMeta::Batch;
            if (soft) outMeta |= BinMeta::Soft;
            outBin.u16(cnt);
            const bool emitSingleObjJson = (!isBatch && !soft && cnt == 1);
            if (outJson) {
                if (emitSingleObjJson) {
                    *outJson += "{\"op\":\"object\",";
                } else {
                    *outJson += "{\"op\":\"object_batch\",\"soft\":";
                    *outJson += (soft ? "true" : "false");
                    *outJson += ",\"count\":";
                    *outJson += std::to_string(cnt);
                    *outJson += ",\"items\":[";
                }
            }
            unsigned char* const firstSpanPtr = firstReadBuf.data();
            unsigned char* const secondSpanPtr = secondReadBuf.data();
            std::array<unsigned char, 4096> itemFirstOut{};
            std::array<SortedObjectField, 64> sortedFields{};
            std::array<size_t, 64> origResultOffsets{};
            std::array<CoalescedGroup, 64> groups{};
            const uint64_t qpcStart = qpcNowNs();
            for (size_t itemIdx = 0; itemIdx < cnt; ++itemIdx) {
                if (outJson && itemIdx) *outJson += ',';
                const auto& item = items[itemIdx];
                try {
                    alive();
                    packet.checkTime();
                    if (item.vtRva >= imageSize || imageSize - item.vtRva < 8)
                        throw Error("object_vtable_rva_outside_image");
                    const uint64_t expectedVt = base + item.vtRva;
                    if (!packet.fastMode) {
                        packet.ensure(process, expectedVt, 8, "vtable");
                        packet.checkRecordedPages(expectedVt, 8,
                            [base](const Region& reg) { return reg.type == MEM_IMAGE && reg.allocation == base; },
                            "object_vtable_mapping_not_main_image");
                        packet.ensure(process, item.addr, 8, "object");
                        packet.checkRecordedPages(item.addr, 8,
                            [](const Region& reg) { return reg.type == MEM_PRIVATE; },
                            "object_address_not_private");
                    }
                    auto checkBatchObj = [&]() {
                        alive();
                        packet.checkTime();
                        uint64_t actualVt = 0;
                        readInto(process, item.addr, &actualVt, 8, alive);
                        if (actualVt != expectedVt) throw Error("object_vtable_mismatch");
                    };
                    checkBatchObj();
                    size_t groupCount = 0;
                    size_t maxSpanSize = 0;
                    size_t totalItemBytes = 0;
                    coalesceObjectFields(item.addr, allFields.data() + item.fBegin, item.fCount,
                        sortedFields, origResultOffsets, groups, groupCount, maxSpanSize, totalItemBytes);
                    for (size_t g = 0; g < groupCount; ++g) {
                        const auto& grp = groups[g];
                        const uint64_t spanAddr = item.addr + grp.startOffset;
                        packet.ensure(process, spanAddr, grp.spanSize, "object_field");
                        auto allEqual = [&]() -> bool {
                            if (std::memcmp(firstSpanPtr, secondSpanPtr, grp.spanSize) == 0) return true;
                            for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                                const auto& sf = sortedFields[k];
                                const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                                if (std::memcmp(firstSpanPtr + rel, secondSpanPtr + rel, sf.size) != 0) return false;
                            }
                            return true;
                        };
                        auto firstDiff = [&]() -> size_t {
                            size_t bestIdx = std::numeric_limits<size_t>::max();
                            for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                                const auto& sf = sortedFields[k];
                                const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                                if (std::memcmp(firstSpanPtr + rel, secondSpanPtr + rel, sf.size) != 0)
                                    bestIdx = std::min(bestIdx, sf.origIndex);
                            }
                            return bestIdx;
                        };
                        for (unsigned attempt = 0;; ++attempt) {
                            readInto(process, spanAddr, firstSpanPtr, grp.spanSize, alive);
                            checkBatchObj();
                            readInto(process, spanAddr, secondSpanPtr, grp.spanSize, alive);
                            checkBatchObj();
                            if (allEqual()) break;
                            if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                                const size_t diffOrig = firstDiff();
                                const auto& diffField = allFields[item.fBegin + diffOrig];
                                size_t diffRel = 0;
                                for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                                    if (sortedFields[k].origIndex == diffOrig) {
                                        diffRel = static_cast<size_t>(sortedFields[k].offset - grp.startOffset);
                                        break;
                                    }
                                }
                                std::vector<unsigned char> fv(firstSpanPtr + diffRel, firstSpanPtr + diffRel + diffField.second);
                                std::vector<unsigned char> sv(secondSpanPtr + diffRel, secondSpanPtr + diffRel + diffField.second);
                                throw differentReads("object_field", item.addr + diffField.first, fv, sv, false);
                            }
                        }
                        for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                            const auto& sf = sortedFields[k];
                            const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                            std::memcpy(itemFirstOut.data() + sf.resultOffset, firstSpanPtr + rel, sf.size);
                        }
                    }
                    packet.anchor(process, item.addr, expectedVt);
                    outBin.u8(1);
                    outBin.u64(item.addr);
                    outBin.u64(item.vtRva);
                    outBin.u16(static_cast<uint16_t>(item.fCount));
                    std::vector<unsigned char> catObj;
                    if (outCaptured) catObj.reserve(item.totalBytes);
                    for (size_t fIdx = 0; fIdx < item.fCount; ++fIdx) {
                        const auto& fld = allFields[item.fBegin + fIdx];
                        const size_t resOff = origResultOffsets[fIdx];
                        outBin.u32(static_cast<uint32_t>(fld.first));
                        outBin.u32(static_cast<uint32_t>(fld.second));
                        outBin.u8(1);
                        outBin.u8(0);
                        outBin.raw(itemFirstOut.data() + resOff, fld.second);
                        if (outCaptured) catObj.insert(catObj.end(), itemFirstOut.data() + resOff, itemFirstOut.data() + resOff + fld.second);
                    }
                    if (outCaptured) outCaptured->push_back(std::move(catObj));
                    if (outJson) {
                        if (emitSingleObjJson) {
                            *outJson += "\"object_address\":\"";
                        } else {
                            *outJson += "{\"ok\":true,\"error\":null,\"object_address\":\"";
                        }
                        appendHexU64(*outJson, item.addr);
                        *outJson += "\",\"vtable_rva\":\"";
                        appendHexU64(*outJson, item.vtRva);
                        *outJson += "\",\"fields\":[";
                        for (size_t fIdx = 0; fIdx < item.fCount; ++fIdx) {
                            if (fIdx) *outJson += ',';
                            const auto& fld = allFields[item.fBegin + fIdx];
                            const size_t resOff = origResultOffsets[fIdx];
                            *outJson += "{\"offset\":\"";
                            appendHexU64(*outJson, fld.first);
                            *outJson += "\",\"size\":";
                            *outJson += std::to_string(fld.second);
                            *outJson += ",\"first_hex\":\"";
                            appendBytesHex(*outJson, itemFirstOut.data() + resOff, fld.second);
                            *outJson += "\",\"stable\":true,\"error\":null}";
                        }
                        *outJson += emitSingleObjJson ? "]" : "]}";
                    }
                } catch (const Error& ie) {
                    const std::string_view rs(ie.what());
                    const bool rec = soft && (rs == "object_vtable_mismatch" || rs == "object_address_not_private"
                        || rs == "range_not_readable" || rs == "read_failed_or_partial"
                        || rs == "unstable_double_read" || rs == "object_vtable_rva_outside_image");
                    if (!rec) throw;
                    outBin.u8(0);
                    outBin.u64(item.addr);
                    outBin.u64(item.vtRva);
                    outBin.str16(ie.what());
                    if (outCaptured) outCaptured->emplace_back();
                    if (outJson) {
                        *outJson += "{\"ok\":false,\"error\":";
                        *outJson += quote(ie.what());
                        *outJson += ",\"fields\":[]}";
                    }
                }
            }
            const uint64_t qpcEnd = qpcNowNs();
            outCapNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
            packet.checkTime();
            if (outJson) {
                if (emitSingleObjJson) {
                    *outJson += ",\"capture_window_ns\":";
                    *outJson += std::to_string(outCapNs);
                    *outJson += '}';
                } else {
                    *outJson += "]}";
                }
            }
            return;
        }

        if (op == BinOp::Chase) {
            ChaseDesc cd = parseChaseBinary(r, flags);
            r.ensureEnd();
            if (cd.startKind == 0) {
                cd.startAddrOrRva = findBinding(0, cd.startAddrOrRva);
                cd.ownerSlot = findBinding(1, cd.ownerSlot);
                cd.expectedOwner = findBinding(2, cd.expectedOwner);
            }
            cd.stopAddr = findBinding(3, cd.stopAddr);
            for (size_t si = 0; si < cd.steps.size(); ++si) {
                cd.steps[si].backlinkAddr = findBinding(static_cast<uint16_t>(4U + si), cd.steps[si].backlinkAddr);
            }
            ChaseResult cr = executeChase(process, cd, base, imageSize, packet, alive);
            outCapNs = cr.captureWindowNs;
            if (cd.soft) outMeta |= BinMeta::Soft;
            if (cr.singleReadUsed) outMeta |= BinMeta::SingleRead | BinMeta::TornPossible;
            else outMeta |= BinMeta::DoubleReadEqual;
            encodeChaseBinary(cr, outBin);
            if (outCaptured) {
                for (const auto& h : cr.hops) {
                    std::vector<unsigned char> cat;
                    for (const auto& c : h.captures) cat.insert(cat.end(), c.begin(), c.end());
                    outCaptured->push_back(std::move(cat));
                }
            }
            if (outJson) {
                *outJson += "{\"op\":\"chase\",";
                appendChaseJsonBody(cr, *outJson);
                *outJson += '}';
            }
            return;
        }

        if (op == BinOp::WalkList) {
            WalkListDesc wd = parseWalkListBinary(r);
            r.ensureEnd();
            wd.headAddr = findBinding(0, wd.headAddr);
            wd.ownerSlot = findBinding(1, wd.ownerSlot);
            wd.expectedOwner = findBinding(2, wd.expectedOwner);
            wd.sentinel = findBinding(3, wd.sentinel);
            WalkListResult wr = executeWalkList(process, wd, base, imageSize, packet, alive, binaryOutputMode);
            outCapNs = wr.captureWindowNs;
            outMeta |= BinMeta::DoubleReadEqual;
            if (wr.truncated) outMeta |= BinMeta::Truncated;
            encodeWalkListBinary(wr, outBin);
            if (outCaptured) {
                for (const auto& n : wr.nodes) outCaptured->push_back(n.data);
            }
            if (outJson) {
                *outJson += "{\"op\":\"walk_list\",";
                appendWalkListJsonBody(wr, *outJson);
                *outJson += '}';
            }
            return;
        }

        throw Error("unknown_binary_opcode");
    };

    auto executeBundleBinary = [&](uint32_t hdrCmdId, uint16_t hdrFlags, BinReader& r, bool emitTextJson) -> bool {
        if (packet.active) throw Error("packet_nested_begin");
        if (!input.pipe()) throw Error("packet_requires_pipe_input");
        const bool fast = (hdrFlags & BinFlag::Fast) != 0;
        const uint32_t maxCmds = r.u32();
        const uint32_t maxMs = r.u32();
        const uint16_t opCount = r.u16();
        if (!opCount || opCount > 128) throw Error("bundle_op_count_invalid");
        struct ParsedBundleOp {
            uint16_t subOp = 0;
            uint16_t subFlags = 0;
            std::vector<BundleBinding> bindings;
            std::string body;
        };
        std::vector<ParsedBundleOp> ops(opCount);
        for (uint16_t i = 0; i < opCount; ++i) {
            ops[i].subOp = r.u16();
            ops[i].subFlags = r.u16();
            const uint16_t nBind = r.u16();
            if (nBind > 192) throw Error("bundle_bindings_invalid");
            ops[i].bindings.resize(nBind);
            for (uint16_t b = 0; b < nBind; ++b) {
                ops[i].bindings[b].operandSlot = r.u16();
                ops[i].bindings[b].refOp = r.u16();
                ops[i].bindings[b].refItem = r.u16();
                ops[i].bindings[b].byteOff = r.u32();
                ops[i].bindings[b].addSigned = r.i64();
            }
            const uint32_t subLen = r.u32();
            if (subLen > kMaxBinBodyBytes) throw Error("binary_frame_malformed");
            r.need(subLen);
            ops[i].body.assign(reinterpret_cast<const char*>(r.data + r.pos), subLen);
            r.skip(subLen);
        }
        r.ensureEnd();

        packet.begin(hdrCmdId, maxCmds, maxMs, fast);
        std::vector<std::vector<std::vector<unsigned char>>> opOutputs(opCount);
        BinWriter bundleOut;
        std::vector<std::string> opBins(opCount);
        std::vector<uint32_t> opMetas(opCount);
        std::vector<uint64_t> opCapNs(opCount);
        std::string resultsJson;
        if (emitTextJson) resultsJson.push_back('[');

        uint32_t currentOp = 0;
        bool inOps = true;
        try {
            const uint64_t qpcBundleStart = qpcNowNs();
            for (uint16_t i = 0; i < opCount; ++i) {
                currentOp = i;
                packet.command(hdrCmdId);
                BinReader subR{reinterpret_cast<const unsigned char*>(ops[i].body.data()), ops[i].body.size(), 0};
                BinWriter subW;
                if (emitTextJson && i) resultsJson.push_back(',');
                runDataSubOp(
                    ops[i].subOp, ops[i].subFlags, subR,
                    ops[i].bindings.empty() ? nullptr : &ops[i].bindings,
                    i, &opOutputs, &opOutputs[i], subW, opMetas[i], opCapNs[i],
                    emitTextJson ? &resultsJson : nullptr);
                opBins[i] = std::move(subW.buf);
            }
            inOps = false;
            uint64_t endCapNs = 0;
            const uint64_t endQueries = packet.validate(process, checkedIdentity, &endCapNs);
            const uint64_t qpcBundleEnd = qpcNowNs();
            const uint64_t totalCapNs = qpcBundleEnd >= qpcBundleStart ? qpcBundleEnd - qpcBundleStart : 0;
            const uint64_t doneId = packet.id;
            const uint32_t doneCmds = static_cast<uint32_t>(packet.commands);
            const uint64_t doneElapsed = packet.elapsed();
            const uint32_t mapPages = static_cast<uint32_t>(packet.mapping.size());
            const uint32_t mapInit = static_cast<uint32_t>(packet.initialRanges.size());
            const uint32_t mapPageSz = static_cast<uint32_t>(systemPageSize());
            const uint32_t mapEndQ = static_cast<uint32_t>(endQueries);
            const uint32_t nAnchors = static_cast<uint32_t>(packet.anchors.size());
            const char* endMapVal = packet.endMappingValidation();
            packet.reset();

            if (emitTextJson) {
                resultsJson.push_back(']');
                payloadBuf.clear();
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(hdrCmdId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"packet_id\":";
                payloadBuf += std::to_string(doneId);
                payloadBuf += ",\"commands\":";
                payloadBuf += std::to_string(doneCmds);
                payloadBuf += ",\"first_command_id\":";
                payloadBuf += std::to_string(doneCmds ? hdrCmdId : 0U);
                payloadBuf += ",\"last_command_id\":";
                payloadBuf += std::to_string(doneCmds ? hdrCmdId : 0U);
                payloadBuf += ",\"elapsed_ms\":";
                payloadBuf += std::to_string(doneElapsed);
                payloadBuf += ",\"capture_window_ns\":";
                payloadBuf += std::to_string(totalCapNs);
                payloadBuf += ",\"mapping_pages\":";
                payloadBuf += std::to_string(mapPages);
                payloadBuf += ",\"mapping_initial_ranges\":";
                payloadBuf += std::to_string(mapInit);
                payloadBuf += ",\"mapping_page_size\":";
                payloadBuf += std::to_string(mapPageSz);
                payloadBuf += ",\"mapping_end_queries\":";
                payloadBuf += std::to_string(mapEndQ);
                payloadBuf += ",\"anchors\":";
                payloadBuf += std::to_string(nAnchors);
                payloadBuf += ",\"pending\":false,\"validated\":true,\"mapping_validation\":\"";
                payloadBuf += endMapVal;
                payloadBuf += "\",\"anchor_validation\":\"per_request_and_end\",\"identity_and_file_verified_at_end\":true,\"product_eligible\":false,\"atomic_snapshot\":false,\"aba_excluded\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null,\"results\":";
                payloadBuf += resultsJson;
                payloadBuf += '}';
                emitFast("native_bundle_finished", payloadBuf, true);
            } else {
                bundleOut.u32(doneCmds);
                bundleOut.u32(doneCmds ? hdrCmdId : 0U);
                bundleOut.u32(doneCmds ? hdrCmdId : 0U);
                bundleOut.u64(doneElapsed);
                bundleOut.u32(mapPages);
                bundleOut.u32(mapInit);
                bundleOut.u32(mapPageSz);
                bundleOut.u32(mapEndQ);
                bundleOut.u32(nAnchors);
                bundleOut.u16(opCount);
                for (uint16_t i = 0; i < opCount; ++i) {
                    bundleOut.u16(ops[i].subOp);
                    bundleOut.u32(opMetas[i]);
                    bundleOut.u64(opCapNs[i]);
                    bundleOut.str32(opBins[i]);
                }
                const uint32_t bMeta = BinMeta::Validated | (fast ? BinMeta::Fast : 0U);
                emitBinaryOk(BinOp::Bundle, hdrCmdId, doneId, totalCapNs, bMeta, bundleOut.buf, true);
            }
            return true;
        } catch (const Error& err) {
            const std::string reason = err.what();
            const bool recoverable = packet.fastMode && (isFastRecoverableReason(reason, true) || (!inOps && err.anchorMismatch));
            if (recoverable) {
                checkedIdentity();
                const uint64_t discardedId = packet.id;
                const uint32_t discardedCmds = static_cast<uint32_t>(packet.commands);
                const uint64_t discardedElapsed = packet.elapsed();
                packet.reset();
                if (binaryOutputMode) {
                    emitBinaryDiscarded(hdrCmdId, discardedId, discardedCmds, discardedElapsed, reason,
                        err.anchorMismatch ? &err : nullptr, inOps ? &currentOp : nullptr);
                } else {
                    payloadBuf.clear();
                    payloadBuf += "{\"command_id\":";
                    payloadBuf += std::to_string(hdrCmdId);
                    payloadBuf += ',';
                    payloadBuf += identityFields;
                    payloadBuf += ",\"packet_id\":";
                    payloadBuf += std::to_string(discardedId);
                    payloadBuf += ",\"commands\":";
                    payloadBuf += std::to_string(discardedCmds);
                    payloadBuf += ",\"reason\":";
                    payloadBuf += quote(reason);
                    if (inOps) {
                        payloadBuf += ",\"failed_op_index\":";
                        payloadBuf += std::to_string(currentOp);
                    }
                    payloadBuf += ",\"packet_invalidated\":true,\"pending\":false,\"validated\":false"
                                  ",\"product_eligible\":false,\"atomic_snapshot\":false,\"aba_excluded\":false,\"runtime_semantics\":null";
                    payloadBuf += anchorMismatchField(err);
                    payloadBuf += '}';
                    emitFast("native_packet_discarded", payloadBuf, true);
                }
                return true;
            }
            throw;
        }
    };

    auto runBinaryFrameLoop = [&]() -> int {
        std::vector<unsigned char> frameBody;
        for (;;) {
            uint32_t hdrCmdId = 0;
            bool commandReceived = false;
            try {
                char hdrBytes[16]{};
                if (!input.readExact(hdrBytes, 16, packet.active ? &packet : nullptr, process, checkedIdentity)) {
                    if (packet.active) throw Error("packet_incomplete_eof");
                    break;
                }
                uint32_t magic = 0, bodyLen = 0;
                uint16_t op = 0, flags = 0;
                std::memcpy(&magic, hdrBytes + 0, 4);
                std::memcpy(&op, hdrBytes + 4, 2);
                std::memcpy(&flags, hdrBytes + 6, 2);
                std::memcpy(&hdrCmdId, hdrBytes + 8, 4);
                std::memcpy(&bodyLen, hdrBytes + 12, 4);
                if (magic != kBinMagic) throw Error("binary_bad_magic");
                if (bodyLen > kMaxBinBodyBytes) throw Error("binary_body_too_large");
                frameBody.resize(bodyLen);
                if (bodyLen > 0) {
                    if (!input.readExact(frameBody.data(), bodyLen, packet.active ? &packet : nullptr, process, checkedIdentity))
                        throw Error("binary_truncated_frame");
                }
                if (op == BinOp::Quit) {
                    if (packet.active) throw Error("packet_incomplete_quit");
                    break;
                }
                commandId = hdrCmdId;
                ++commandsServed;
                commandReceived = true;
                if (!packet.active) checkedIdentity();
                else alive();

                BinReader r{frameBody.data(), frameBody.size(), 0};
                if (op == BinOp::Discard) {
                    const uint64_t reqId = r.u64();
                    r.ensureEnd();
                    if (!packet.active) throw Error("packet_not_active");
                    if (reqId != packet.id) throw Error("packet_id_mismatch");
                    const uint64_t dId = packet.id;
                    const uint32_t dCmds = static_cast<uint32_t>(packet.commands);
                    const uint64_t dEl = packet.elapsed();
                    packet.reset();
                    emitBinaryDiscarded(hdrCmdId, dId, dCmds, dEl, "packet_discarded_by_client");
                    continue;
                }
                if (packet.active) packet.checkTime();

                if (op == BinOp::Begin) {
                    if (packet.active) throw Error("packet_nested_begin");
                    if (!input.pipe()) throw Error("packet_requires_pipe_input");
                    const uint32_t maxC = r.u32();
                    const uint32_t maxM = r.u32();
                    r.ensureEnd();
                    const bool fast = (flags & BinFlag::Fast) != 0;
                    packet.begin(hdrCmdId, maxC, maxM, fast);
                    BinWriter bw;
                    bw.u32(maxC);
                    bw.u32(maxM);
                    emitBinaryOk(BinOp::Begin, hdrCmdId, packet.id, 0, fast ? BinMeta::Fast : 0U, bw.buf, true);
                    continue;
                }

                if (op == BinOp::End) {
                    if (!packet.active) throw Error("packet_not_active");
                    const uint64_t reqId = r.u64();
                    r.ensureEnd();
                    if (reqId != packet.id) throw Error("packet_id_mismatch");
                    const bool isRetry = (flags & BinFlag::Fast) != 0;
                    uint64_t endCapNs = 0;
                    uint64_t endQueries = 0;
                    try {
                        endQueries = packet.validate(process, checkedIdentity, &endCapNs);
                    } catch (const Error& err) {
                        if (!isRetry || !err.anchorMismatch) throw;
                        checkedIdentity();
                        packet.checkTime();
                        const uint64_t dId = packet.id;
                        const uint32_t dCmds = static_cast<uint32_t>(packet.commands);
                        const uint64_t dEl = packet.elapsed();
                        packet.reset();
                        emitBinaryDiscarded(hdrCmdId, dId, dCmds, dEl, err.what(), &err, nullptr);
                        continue;
                    }
                    BinWriter bw;
                    bw.u32(static_cast<uint32_t>(packet.commands));
                    bw.u32(static_cast<uint32_t>(packet.firstCommand));
                    bw.u32(static_cast<uint32_t>(packet.lastCommand));
                    bw.u64(packet.elapsed());
                    bw.u32(static_cast<uint32_t>(packet.mapping.size()));
                    bw.u32(static_cast<uint32_t>(packet.initialRanges.size()));
                    bw.u32(static_cast<uint32_t>(systemPageSize()));
                    bw.u32(static_cast<uint32_t>(endQueries));
                    bw.u32(static_cast<uint32_t>(packet.anchors.size()));
                    const uint64_t doneId = packet.id;
                    const uint32_t meta = BinMeta::Validated | (packet.fastMode ? BinMeta::Fast : 0U);
                    packet.reset();
                    emitBinaryOk(BinOp::End, hdrCmdId, doneId, endCapNs, meta, bw.buf, true);
                    continue;
                }

                if (op == BinOp::Bundle) {
                    executeBundleBinary(hdrCmdId, flags, r, false);
                    continue;
                }

                if (op == BinOp::ScanVtable) {
                    if (packet.active) throw Error("scan_vtable_forbidden_in_packet");
                    const uint64_t vtableRva = r.u64();
                    const uint32_t maxHits = r.u32();
                    const uint32_t maxMs = r.u32();
                    const bool hasStart = r.u8() != 0;
                    const uint64_t startAddress = r.u64();
                    r.ensureEnd();
                    if (!maxHits || maxHits > 64) throw Error("scan_vtable_max_hits_invalid");
                    if (!maxMs || maxMs > 15000) throw Error("scan_vtable_max_ms_invalid");
                    if (hasStart && (startAddress & 7ULL)) throw Error("scan_vtable_start_invalid");
                    if (vtableRva >= imageSize || imageSize - vtableRva < 8) throw Error("scan_vtable_rva_outside_image");
                    for (const auto& reg : regions(process, base + vtableRva, 8))
                        if (reg.type != MEM_IMAGE || reg.allocation != base) throw Error("scan_vtable_mapping_not_main_image");
                    SYSTEM_INFO sys{};
                    GetSystemInfo(&sys);
                    const uint64_t maxApp = reinterpret_cast<uint64_t>(sys.lpMaximumApplicationAddress);
                    const uint64_t endAddr = maxApp == std::numeric_limits<uint64_t>::max() ? maxApp : maxApp + 1;
                    uint64_t cursor = std::max(hasStart ? startAddress : 0ULL, reinterpret_cast<uint64_t>(sys.lpMinimumApplicationAddress));
                    if (cursor >= endAddr) throw Error("scan_vtable_start_invalid");
                    const uint64_t target = base + vtableRva;
                    const auto began = std::chrono::steady_clock::now();
                    auto elMs = [&began]() -> uint64_t {
                        return static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - began).count());
                    };
                    uint64_t scannedBytes = 0;
                    std::vector<uint64_t> hits;
                    hits.reserve(maxHits);
                    constexpr size_t kChunkSz = 256ULL * 1024;
                    std::vector<unsigned char> chunk(kChunkSz);
                    bool hitLim = false, timeLim = false, qStop = false, onePage = false;
                    size_t regCnt = 0;
                    while (cursor < endAddr) {
                        if (hits.size() >= maxHits) { hitLim = true; break; }
                        if (elMs() >= maxMs) { timeLim = true; break; }
                        if ((regCnt++ & 63U) == 0) alive();
                        MEMORY_BASIC_INFORMATION info{};
                        if (queryMemory(process, cursor, info) != sizeof(info)) { qStop = true; break; }
                        const uint64_t rBase = reinterpret_cast<uint64_t>(info.BaseAddress);
                        if (!info.RegionSize || rBase > cursor || rBase > std::numeric_limits<uint64_t>::max() - info.RegionSize || rBase + info.RegionSize <= cursor) { qStop = true; break; }
                        const uint64_t rEnd = std::min(endAddr, rBase + info.RegionSize);
                        const DWORD prot = info.Protect & 0xff;
                        if (info.State != MEM_COMMIT || info.Type != MEM_PRIVATE || prot != PAGE_READWRITE || (info.Protect & kSearchAvoids)) { cursor = rEnd; continue; }
                        uint64_t pos = (cursor + 7ULL) & ~7ULL;
                        size_t chkCnt = 0;
                        bool regChg = false;
                        while (pos + 8 <= rEnd) {
                            cursor = pos;
                            if (hits.size() >= maxHits) { hitLim = true; break; }
                            if (elMs() >= maxMs) { timeLim = true; break; }
                            if ((chkCnt++ & 31U) == 31U) alive();
                            const uint64_t most = onePage ? 4096 - (pos & 4095ULL) : kChunkSz;
                            const size_t len = static_cast<size_t>(std::min<uint64_t>(rEnd - pos, most) & ~7ULL);
                            if (len < 8) break;
                            SIZE_T act = 0;
                            BOOL okR = FALSE;
                            { Measure m(metrics.rpm); okR = ReadProcessMemory(process, reinterpret_cast<void*>(pos), chunk.data(), len, &act); }
                            if (!okR) alive();
                            metrics.bytesRead += act;
                            const size_t usable = static_cast<size_t>(act) & ~static_cast<size_t>(7);
                            scannedBytes += usable;
                            for (size_t off = 0; off + 8 <= usable; off += 8) {
                                uint64_t val = 0; std::memcpy(&val, chunk.data() + off, 8);
                                if (val != target) continue;
                                const uint64_t cand = pos + off;
                                try {
                                    uint64_t ver = 0; readInto(process, cand, &ver, 8, alive); alive();
                                    if (ver == target) {
                                        hits.push_back(cand);
                                        if (hits.size() >= maxHits) { cursor = cand + 8; hitLim = true; break; }
                                    }
                                } catch (const Error& err) {
                                    if (std::string_view(err.what()) == "process_exited_or_identity_changed") throw;
                                    alive();
                                }
                            }
                            if (hitLim) break;
                            if (!okR) { cursor = usable || !onePage ? pos + usable : pos + len; onePage = !usable && !onePage; regChg = true; break; }
                            onePage = false;
                            pos += len;
                        }
                        if (hitLim || timeLim) break;
                        if (!regChg) cursor = rEnd;
                    }
                    checkedIdentity();
                    const uint64_t elapsedMs = elMs();
                    const bool complete = !hitLim && !timeLim && !qStop && cursor >= endAddr;
                    const uint64_t nextAddress = (hitLim || timeLim) && cursor < endAddr ? cursor : 0;
                    BinWriter bw;
                    bw.u64(vtableRva);
                    bw.u64(scannedBytes);
                    bw.u64(elapsedMs);
                    bw.u64(nextAddress);
                    bw.u16(static_cast<uint16_t>(hits.size()));
                    for (uint64_t h : hits) bw.u64(h);
                    emitBinaryOk(BinOp::ScanVtable, hdrCmdId, 0, 0, complete ? BinMeta::Complete : 0U, bw.buf, true);
                    continue;
                }

                if (packet.active) packet.command(hdrCmdId);
                BinWriter opBin;
                uint32_t opMeta = 0;
                uint64_t opCap = 0;
                runDataSubOp(op, flags, r, nullptr, 0, nullptr, nullptr, opBin, opMeta, opCap, nullptr);
                emitBinaryOk(op, hdrCmdId, packet.active ? packet.id : 0ULL, opCap, opMeta, opBin.buf, !input.hasPendingData());
            } catch (const Error& err) {
                const std::string reason = err.what();
                if (packet.active && packet.fastMode && isFastRecoverableReason(reason, commandReceived)) {
                    try {
                        checkedIdentity();
                        const uint64_t dId = packet.id;
                        const uint32_t dCmds = static_cast<uint32_t>(packet.commands);
                        const uint64_t dEl = packet.elapsed();
                        packet.reset();
                        emitBinaryDiscarded(hdrCmdId, dId, dCmds, dEl, reason, err.anchorMismatch ? &err : nullptr, nullptr);
                        continue;
                    } catch (const Error& idErr) {
                        emitBinaryError(hdrCmdId, idErr, true, packet.id);
                        input.close();
                        return 2;
                    }
                }
                const bool terminal = packet.active || reason == "process_exited_or_identity_changed" || reason == "image_file_identity_changed"
                    || reason == "server_input_wait_failed" || reason == "server_input_signal_failed" || reason == "server_input_read_failed"
                    || reason == "binary_bad_magic" || reason == "binary_body_too_large" || reason == "binary_truncated_frame";
                emitBinaryError(hdrCmdId, err, terminal, packet.active ? packet.id : 0ULL);
                if (terminal) { input.close(); return 2; }
            }
        }
        if (!input.close()) throw Error("server_input_reader_shutdown_failed");
        BinWriter stopW;
        stopW.u64(commandsServed);
        stopW.u64(qpcNowNs());
        emitBinaryRawFrame(BinRsp::ServerStopped, 0, 0, stopW.buf.data(), stopW.buf.size(), true);
        return 0;
    };

    if (binaryOutputMode) {
        return runBinaryFrameLoop();
    }
    for (;;) {
        const uint64_t nextCommand = commandId + 1;
        bool commandReceived = false;
        try {
            const auto received = input.next(line, packet.active ? &packet : nullptr, process, checkedIdentity);
            if (received == ServerInput::Result::eof) {
                if (packet.active) throw Error("packet_incomplete_eof");
                break;
            }
            if (received == ServerInput::Result::tooLong) throw Error("command_line_exceeds_4096");
            if (line == "quit") {
                if (packet.active) throw Error("packet_incomplete_quit");
                break;
            }
            std::string_view rest(line);
            std::string_view verb, extra;
            std::array<std::string_view, 5> arguments;
            if (!nextAsciiToken(rest, verb)) {
                commandId = nextCommand;
                commandReceived = true;
                ++commandsServed;
                if (packet.active) packet.checkTime();
                throw Error("unknown_server_command");
            }
            if (verb == "binary") {
                std::string_view modeTok;
                commandId = nextCommand;
                commandReceived = true;
                if (!nextAsciiToken(rest, modeTok) || modeTok != "1" || nextAsciiToken(rest, extra))
                    throw Error("binary_requires_1");
                if (packet.active) throw Error("binary_forbidden_in_packet");
                checkedIdentity();
                commandId = nextCommand - 1;
                switchToBinary();
                return runBinaryFrameLoop();
            }
            commandId = nextCommand;
            commandReceived = true;
            ++commandsServed;
            if (!packet.active) {
                checkedIdentity();
            } else {
                alive();
            }
            if (verb == "bundle") {
                const JsonVal j = parseJson(rest);
                if (j.type != JsonVal::Type::Obj) throw Error("bundle_invalid_json");
                const bool bFast = j.find("fast") ? j.find("fast")->asBool() : false;
                const auto* mc = j.find("max_commands");
                const auto* me = j.find("max_elapsed_ms");
                const auto* opsArr = j.find("ops");
                if (!mc || !me || !opsArr || opsArr->type != JsonVal::Type::Arr) throw Error("bundle_missing_fields");
                if (opsArr->arr.empty() || opsArr->arr.size() > 128) throw Error("bundle_op_count_invalid");
                const uint64_t mc64 = mc->asU64();
                const uint64_t me64 = me->asU64();
                if (!mc64 || mc64 > 12000ULL || !me64 || me64 > 300000ULL)
                    throw Error("bundle_bounds_invalid");
                auto reqField = [](const JsonVal& obj, std::string_view k, const char* err) -> const JsonVal* {
                    const auto* f = obj.find(k);
                    if (!f) throw Error(err);
                    return f;
                };
                auto valU32 = [](const JsonVal* f, const char* err) -> uint32_t {
                    if (!f) throw Error(err);
                    const uint64_t v = f->asU64();
                    if (v > 0xFFFFFFFFULL) throw Error(err);
                    return static_cast<uint32_t>(v);
                };
                BinWriter bw;
                bw.u32(static_cast<uint32_t>(mc64));
                bw.u32(static_cast<uint32_t>(me64));
                bw.u16(static_cast<uint16_t>(opsArr->arr.size()));
                for (const auto& ov : opsArr->arr) {
                    if (ov.type != JsonVal::Type::Obj) throw Error("bundle_op_invalid");
                    const auto* opVal = ov.find("op");
                    if (!opVal) throw Error("bundle_op_invalid");
                    const auto opName = opVal->asStr();
                    uint16_t subOp = 0;
                    uint16_t subFlags = 0;
                    std::vector<BundleBinding> bindings;
                    BinWriter subBody;
                    auto readValOrBind = [&](const JsonVal* fieldVal, uint16_t slot) -> uint64_t {
                        if (!fieldVal) throw Error("bundle_missing_operand");
                        if (fieldVal->type == JsonVal::Type::Obj) {
                            const auto* rop = fieldVal->find("ref_op");
                            const auto* boff = fieldVal->find("byte_off");
                            if (!rop || !boff) throw Error("bundle_binding_invalid");
                            const uint64_t rop64 = rop->asU64();
                            const uint64_t rit64 = fieldVal->find("ref_item") ? fieldVal->find("ref_item")->asU64() : 0ULL;
                            const uint64_t boff64 = boff->asU64();
                            if (rop64 > 0xFFFFULL || rit64 > 0xFFFFULL || boff64 > 0xFFFFFFFFULL)
                                throw Error("bundle_binding_invalid");
                            BundleBinding b;
                            b.operandSlot = slot;
                            b.refOp = static_cast<uint16_t>(rop64);
                            b.refItem = static_cast<uint16_t>(rit64);
                            b.byteOff = static_cast<uint32_t>(boff64);
                            b.addSigned = fieldVal->find("add") ? fieldVal->find("add")->asI64() : 0;
                            bindings.push_back(b);
                            return 0;
                        }
                        return fieldVal->asU64();
                    };
                    if (opName == "read" || opName == "read_single") {
                        subOp = BinOp::Read;
                        if (opName == "read_single") subFlags |= BinFlag::SingleRead;
                        subBody.u64(readValOrBind(ov.find("address"), 0));
                        subBody.u32(valU32(ov.find("size"), "read_size_must_be_1_to_65536"));
                        subBody.u64(readValOrBind(ov.find("owner_slot"), 1));
                        subBody.u64(readValOrBind(ov.find("expected_owner"), 2));
                        subBody.u32(valU32(ov.find("span"), "absolute_read_requires_bounded_owner_anchor"));
                    } else if (opName == "read_batch" || opName == "read_batch_soft") {
                        subOp = BinOp::ReadBatch;
                        if (opName == "read_batch_soft") subFlags |= BinFlag::Soft;
                        if (ov.find("single_read") && ov.find("single_read")->asBool()) subFlags |= BinFlag::SingleRead;
                        const auto* items = ov.find("requests");
                        if (!items || items->type != JsonVal::Type::Arr || items->arr.empty() || items->arr.size() > 64)
                            throw Error("bundle_op_invalid");
                        subBody.u16(static_cast<uint16_t>(items->arr.size()));
                        for (size_t ri = 0; ri < items->arr.size(); ++ri) {
                            const auto& rv = items->arr[ri];
                            if (rv.type == JsonVal::Type::Arr && rv.arr.size() == 5) {
                                subBody.u64(readValOrBind(&rv.arr[0], static_cast<uint16_t>(ri * 3U + 0U)));
                                subBody.u32(valU32(&rv.arr[1], "read_size_must_be_1_to_65536"));
                                subBody.u64(readValOrBind(&rv.arr[2], static_cast<uint16_t>(ri * 3U + 1U)));
                                subBody.u64(readValOrBind(&rv.arr[3], static_cast<uint16_t>(ri * 3U + 2U)));
                                subBody.u32(valU32(&rv.arr[4], "absolute_read_requires_bounded_owner_anchor"));
                            } else throw Error("bundle_op_invalid");
                        }
                    } else if (opName == "module" || opName == "module_batch") {
                        subOp = BinOp::Module;
                        if (opName == "module_batch") subFlags |= BinFlag::Batch;
                        if (opName == "module_batch") {
                            const auto* items = ov.find("requests");
                            if (!items || items->type != JsonVal::Type::Arr || items->arr.empty() || items->arr.size() > 64)
                                throw Error("bundle_op_invalid");
                            subBody.u16(static_cast<uint16_t>(items->arr.size()));
                            for (const auto& rv : items->arr) {
                                if (rv.type != JsonVal::Type::Arr || rv.arr.size() != 2) throw Error("bundle_op_invalid");
                                subBody.u64(rv.arr[0].asU64());
                                subBody.u32(valU32(&rv.arr[1], "read_size_must_be_1_to_65536"));
                            }
                        } else {
                            subBody.u16(1);
                            subBody.u64(reqField(ov, "rva", "bundle_missing_operand")->asU64());
                            subBody.u32(valU32(ov.find("size"), "read_size_must_be_1_to_65536"));
                        }
                    } else if (opName == "object" || opName == "object_batch") {
                        subOp = BinOp::ObjectBatch;
                        if (opName == "object_batch") subFlags |= BinFlag::Batch;
                        if (ov.find("soft") && ov.find("soft")->asBool()) subFlags |= BinFlag::Soft;
                        if (opName == "object_batch") {
                            const auto* items = ov.find("requests");
                            if (!items || items->type != JsonVal::Type::Arr || items->arr.empty() || items->arr.size() > 64)
                                throw Error("bundle_op_invalid");
                            subBody.u16(static_cast<uint16_t>(items->arr.size()));
                            for (size_t oi = 0; oi < items->arr.size(); ++oi) {
                                const auto& iv = items->arr[oi];
                                if (iv.type != JsonVal::Type::Arr || iv.arr.size() != 3 || iv.arr[2].type != JsonVal::Type::Arr
                                    || iv.arr[2].arr.empty() || iv.arr[2].arr.size() > 64)
                                    throw Error("bundle_op_invalid");
                                subBody.u64(readValOrBind(&iv.arr[0], static_cast<uint16_t>(oi)));
                                subBody.u64(iv.arr[1].asU64());
                                const auto& flds = iv.arr[2].arr;
                                subBody.u16(static_cast<uint16_t>(flds.size()));
                                for (const auto& fv : flds) {
                                    if (fv.type != JsonVal::Type::Arr || fv.arr.size() != 2) throw Error("field_range_invalid");
                                    subBody.u32(valU32(&fv.arr[0], "field_range_invalid"));
                                    subBody.u32(valU32(&fv.arr[1], "field_range_invalid"));
                                }
                            }
                        } else {
                            const auto* fldsVal = ov.find("fields");
                            if (!fldsVal || fldsVal->type != JsonVal::Type::Arr || fldsVal->arr.empty() || fldsVal->arr.size() > 64)
                                throw Error("field_range_invalid");
                            subBody.u16(1);
                            subBody.u64(readValOrBind(ov.find("address"), 0));
                            subBody.u64(reqField(ov, "vtable_rva", "bundle_missing_operand")->asU64());
                            const auto& flds = fldsVal->arr;
                            subBody.u16(static_cast<uint16_t>(flds.size()));
                            for (const auto& fv : flds) {
                                if (fv.type != JsonVal::Type::Arr || fv.arr.size() != 2) throw Error("field_range_invalid");
                                subBody.u32(valU32(&fv.arr[0], "field_range_invalid"));
                                subBody.u32(valU32(&fv.arr[1], "field_range_invalid"));
                            }
                        }
                    } else if (opName == "chase") {
                        subOp = BinOp::Chase;
                        ChaseDesc cd = parseChaseJson(ov, true);
                        if (cd.soft) subFlags |= BinFlag::Soft;
                        if (!cd.doubleRead) subFlags |= BinFlag::SingleRead;
                        subBody.u8(cd.startKind);
                        subBody.u64(cd.startKind == 0 ? readValOrBind(ov.find("start_addr"), 0) : cd.startAddrOrRva);
                        subBody.u64(cd.startKind == 0 ? readValOrBind(ov.find("owner_slot"), 1) : 0ULL);
                        subBody.u64(cd.startKind == 0 ? readValOrBind(ov.find("expected_owner"), 2) : 0ULL);
                        subBody.u32(cd.startSpan);
                        subBody.u16(cd.maxHops);
                        subBody.u64(ov.find("stop_addr") ? readValOrBind(ov.find("stop_addr"), 3) : 0ULL);
                        subBody.u8(cd.repeat ? 1 : 0);
                        subBody.u8(cd.allowUnaligned ? 1 : 0);
                        subBody.u16(static_cast<uint16_t>(cd.steps.size()));
                        const auto* stepsJson = ov.find("steps");
                        for (size_t si = 0; si < cd.steps.size(); ++si) {
                            const auto& st = cd.steps[si];
                            const auto* stepBa = stepsJson ? stepsJson->arr[si].find("backlink_addr") : nullptr;
                            subBody.u32(st.nextOff);
                            subBody.u64(st.ptrMask);
                            subBody.u8(st.ptrShift);
                            subBody.u32(st.span);
                            subBody.u64(st.expectedVtableRva);
                            subBody.u32(st.backlinkOff);
                            subBody.u8(st.backlinkMode);
                            subBody.u64(stepBa ? readValOrBind(stepBa, static_cast<uint16_t>(4U + si)) : st.backlinkAddr);
                            subBody.u8(st.indexScale);
                            subBody.u16(static_cast<uint16_t>(st.captures.size()));
                            for (const auto& cp : st.captures) {
                                subBody.u32(cp.first);
                                subBody.u32(cp.second);
                            }
                        }
                    } else if (opName == "walk_list") {
                        subOp = BinOp::WalkList;
                        WalkListDesc wd = parseWalkListJson(ov, true);
                        subBody.u64(readValOrBind(ov.find("head_addr"), 0));
                        subBody.u64(readValOrBind(ov.find("owner_slot"), 1));
                        subBody.u64(readValOrBind(ov.find("expected_owner"), 2));
                        subBody.u32(wd.span);
                        subBody.u64(ov.find("sentinel") ? readValOrBind(ov.find("sentinel"), 3) : 0ULL);
                        subBody.u32(wd.nextOff);
                        subBody.u32(wd.prevOff);
                        subBody.u32(wd.nodeReadSize);
                        subBody.u32(wd.nodeSpan);
                        subBody.u32(wd.maxNodes);
                        subBody.u32(wd.maxTotalBytes);
                        subBody.u8(wd.anchorMode);
                        subBody.u8(wd.hasFilter ? 1 : 0);
                        subBody.u32(wd.filterOff);
                        subBody.u64(wd.filterMask);
                        subBody.u64(wd.filterEq);
                        subBody.u8(wd.filterIsRva ? 1 : 0);
                        subBody.u8(wd.filterMode);
                        subBody.u16(static_cast<uint16_t>(wd.extractRanges.size()));
                        for (const auto& rg : wd.extractRanges) {
                            subBody.u32(rg.first);
                            subBody.u32(rg.second);
                        }
                    } else {
                        throw Error("bundle_unknown_sub_op");
                    }
                    bw.u16(subOp);
                    bw.u16(subFlags);
                    bw.u16(static_cast<uint16_t>(bindings.size()));
                    for (const auto& b : bindings) {
                        bw.u16(b.operandSlot);
                        bw.u16(b.refOp);
                        bw.u16(b.refItem);
                        bw.u32(b.byteOff);
                        bw.i64(b.addSigned);
                    }
                    bw.str32(subBody.buf);
                }
                BinReader br{reinterpret_cast<const unsigned char*>(bw.buf.data()), bw.buf.size(), 0};
                executeBundleBinary(static_cast<uint32_t>(commandId), bFast ? BinFlag::Fast : 0U, br, true);
                continue;
            }
            if (verb == "discard") {
                std::string_view id;
                if (!nextAsciiToken(rest, id) || nextAsciiToken(rest, extra))
                    throw Error("packet_discard_requires_id");
                const uint64_t requestedId = parseU64Ascii(id);
                if (!packet.active) throw Error("packet_not_active");
                if (requestedId != packet.id) throw Error("packet_id_mismatch");
                const uint64_t discardedId = packet.id;
                const uint64_t discardedCommands = packet.commands;
                const uint64_t elapsedMs = packet.elapsed();
                packet.reset();
                payloadBuf.clear();
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"packet_id\":";
                payloadBuf += std::to_string(discardedId);
                payloadBuf += ",\"commands\":";
                payloadBuf += std::to_string(discardedCommands);
                payloadBuf += ",\"elapsed_ms\":";
                payloadBuf += std::to_string(elapsedMs);
                payloadBuf += ",\"reason\":\"packet_discarded_by_client\",\"packet_invalidated\":true,\"pending\":false,\"validated\":false"
                              ",\"product_eligible\":false,\"atomic_snapshot\":false,\"aba_excluded\":false,\"runtime_semantics\":null}";
                emitFast("native_packet_discarded", payloadBuf, true);
                continue;
            }
            if (packet.active) packet.checkTime();
            if (verb == "begin" || verb == "begin_fast") {
                if (packet.active) throw Error("packet_nested_begin");
                if (!input.pipe()) throw Error("packet_requires_pipe_input");
                std::string_view commands, milliseconds;
                if (!nextAsciiToken(rest, commands) || !nextAsciiToken(rest, milliseconds) || nextAsciiToken(rest, extra))
                    throw Error("packet_begin_requires_two_limits");
                packet.begin(commandId, parseU64Ascii(commands), parseU64Ascii(milliseconds), verb == "begin_fast");
                payloadBuf.clear();
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"max_commands\":";
                payloadBuf += std::to_string(packet.maximumCommands);
                payloadBuf += ",\"max_elapsed_ms\":";
                payloadBuf += std::to_string(packet.maximumMilliseconds);
                payloadBuf += ",\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false,\"runtime_semantics\":null";
                payloadBuf += packet.pending();
                payloadBuf += '}';
                emitFast("native_packet_started", payloadBuf, true);
                continue;
            }
            if (verb == "end" || verb == "end_retry") {
                if (!packet.active) throw Error("packet_not_active");
                std::string_view id;
                if (!nextAsciiToken(rest, id) || nextAsciiToken(rest, extra)) throw Error("packet_end_requires_id");
                if (parseU64Ascii(id) != packet.id) throw Error("packet_id_mismatch");
                uint64_t endQueries = 0;
                uint64_t captureWindowNs = 0;
                try {
                    endQueries = packet.validate(process, checkedIdentity, &captureWindowNs);
                } catch (const Error& error) {
                    if (verb != "end_retry" || !error.anchorMismatch) throw;
                    // This packet never validates. A later begin must recreate
                    // every ownership and mapping check from current state.
                    checkedIdentity(); packet.checkTime();
                    payloadBuf.clear();
                    payloadBuf += "{\"command_id\":";
                    payloadBuf += std::to_string(commandId);
                    payloadBuf += ',';
                    payloadBuf += identityFields;
                    payloadBuf += ",\"packet_id\":";
                    payloadBuf += std::to_string(packet.id);
                    payloadBuf += ",\"commands\":";
                    payloadBuf += std::to_string(packet.commands);
                    payloadBuf += ",\"reason\":";
                    payloadBuf += quote(error.what());
                    payloadBuf += ",\"packet_invalidated\":true,\"pending\":false,\"validated\":false"
                                  ",\"product_eligible\":false,\"atomic_snapshot\":false,\"aba_excluded\":false,\"runtime_semantics\":null";
                    payloadBuf += anchorMismatchField(error);
                    payloadBuf += '}';
                    emitFast("native_packet_discarded", payloadBuf, true);
                    packet.reset();
                    continue;
                }
                payloadBuf.clear();
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"packet_id\":";
                payloadBuf += std::to_string(packet.id);
                payloadBuf += ",\"commands\":";
                payloadBuf += std::to_string(packet.commands);
                payloadBuf += ",\"first_command_id\":";
                payloadBuf += std::to_string(packet.firstCommand);
                payloadBuf += ",\"last_command_id\":";
                payloadBuf += std::to_string(packet.lastCommand);
                payloadBuf += ",\"elapsed_ms\":";
                payloadBuf += std::to_string(packet.elapsed());
                payloadBuf += ",\"capture_window_ns\":";
                payloadBuf += std::to_string(captureWindowNs);
                payloadBuf += ",\"mapping_pages\":";
                payloadBuf += std::to_string(packet.mapping.size());
                payloadBuf += ",\"mapping_initial_ranges\":";
                payloadBuf += std::to_string(packet.initialRanges.size());
                payloadBuf += ",\"mapping_page_size\":";
                payloadBuf += std::to_string(systemPageSize());
                payloadBuf += ",\"mapping_end_queries\":";
                payloadBuf += std::to_string(endQueries);
                payloadBuf += ",\"anchors\":";
                payloadBuf += std::to_string(packet.anchors.size());
                payloadBuf += ",\"pending\":false,\"validated\":true,\"mapping_validation\":\"";
                payloadBuf += packet.endMappingValidation();
                payloadBuf += "\",\"anchor_validation\":\"per_request_and_end\",\"identity_and_file_verified_at_end\":true,\"product_eligible\":false,\"atomic_snapshot\":false,\"aba_excluded\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null}";
                emitFast("native_packet_finished", payloadBuf, true);
                packet.reset();
                continue;
            }
            if (verb == "scan_vtable") {
                if (packet.active) throw Error("scan_vtable_forbidden_in_packet");
                std::string_view rvaText, hitsText, msText;
                if (!nextAsciiToken(rest, rvaText)) throw Error("scan_vtable_requires_rva");
                const uint64_t vtableRva = parseU64Ascii(rvaText);
                uint64_t maxHits = 8;
                uint64_t maxMs = 3000;
                if (nextAsciiToken(rest, hitsText)) {
                    maxHits = parseU64Ascii(hitsText);
                    if (!maxHits || maxHits > 64) throw Error("scan_vtable_max_hits_invalid");
                }
                if (nextAsciiToken(rest, msText)) {
                    maxMs = parseU64Ascii(msText);
                    if (!maxMs || maxMs > 15000) throw Error("scan_vtable_max_ms_invalid");
                }
                uint64_t startAddress = 0;
                std::string_view startText;
                if (nextAsciiToken(rest, startText)) {
                    startAddress = parseU64Ascii(startText);
                    if (startAddress & 7ULL) throw Error("scan_vtable_start_invalid");
                }
                if (nextAsciiToken(rest, extra)) throw Error("unexpected_server_argument");
                if (vtableRva >= imageSize || imageSize - vtableRva < 8)
                    throw Error("scan_vtable_rva_outside_image");
                for (const auto& region : regions(process, base + vtableRva, 8))
                    if (region.type != MEM_IMAGE || region.allocation != base)
                        throw Error("scan_vtable_mapping_not_main_image");
                SYSTEM_INFO system{};
                GetSystemInfo(&system);
                const uint64_t maxApp = reinterpret_cast<uint64_t>(system.lpMaximumApplicationAddress);
                const uint64_t end = maxApp == std::numeric_limits<uint64_t>::max() ? maxApp : maxApp + 1;
                // A caller that searches in slices passes the next_address of the slice before.
                uint64_t cursor = std::max(startAddress, reinterpret_cast<uint64_t>(system.lpMinimumApplicationAddress));
                if (cursor >= end) throw Error("scan_vtable_start_invalid");
                const uint64_t target = base + vtableRva;
                const auto began = std::chrono::steady_clock::now();
                auto elapsedScanMs = [&began]() -> uint64_t {
                    return static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now() - began).count());
                };
                uint64_t scannedBytes = 0;
                std::vector<uint64_t> hits;
                hits.reserve(static_cast<size_t>(maxHits));
                constexpr size_t kChunkSize = 256ULL * 1024;
                std::vector<unsigned char> chunk(kChunkSize);
                bool hitLimit = false;
                bool timeLimit = false;
                bool queryStopped = false;
                bool onePage = false;  // after a failed read, look for the bad page one page at a time
                size_t regionCount = 0;
                while (cursor < end) {
                    if (hits.size() >= maxHits) { hitLimit = true; break; }
                    if (elapsedScanMs() >= maxMs) { timeLimit = true; break; }
                    if ((regionCount++ & 63U) == 0) alive();
                    MEMORY_BASIC_INFORMATION info{};
                    if (queryMemory(process, cursor, info) != sizeof(info)) { queryStopped = true; break; }
                    const uint64_t regionBase = reinterpret_cast<uint64_t>(info.BaseAddress);
                    if (!info.RegionSize || regionBase > cursor || regionBase > std::numeric_limits<uint64_t>::max() - info.RegionSize || regionBase + info.RegionSize <= cursor) {
                        queryStopped = true;
                        break;
                    }
                    const uint64_t regionEnd = std::min(end, regionBase + info.RegionSize);
                    const DWORD protect = info.Protect & 0xff;
                    if (info.State != MEM_COMMIT || info.Type != MEM_PRIVATE || protect != PAGE_READWRITE || (info.Protect & kSearchAvoids)) {
                        cursor = regionEnd;
                        continue;
                    }
                    uint64_t pos = (cursor + 7ULL) & ~7ULL;
                    size_t chunkCount = 0;
                    bool regionChanged = false;
                    while (pos + 8 <= regionEnd) {
                        cursor = pos;
                        if (hits.size() >= maxHits) { hitLimit = true; break; }
                        if (elapsedScanMs() >= maxMs) { timeLimit = true; break; }
                        if ((chunkCount++ & 31U) == 31U) alive();
                        const uint64_t most = onePage ? 4096 - (pos & 4095ULL) : kChunkSize;
                        const size_t length = static_cast<size_t>(std::min<uint64_t>(regionEnd - pos, most) & ~7ULL);
                        if (length < 8) break;
                        SIZE_T actual = 0;
                        BOOL ok = FALSE;
                        {
                            Measure measured(metrics.rpm);
                            ok = ReadProcessMemory(process, reinterpret_cast<void*>(pos), chunk.data(), length, &actual);
                        }
                        if (!ok) alive();
                        metrics.bytesRead += actual;
                        const size_t usable = static_cast<size_t>(actual) & ~static_cast<size_t>(7);
                        scannedBytes += usable;
                        for (size_t offset = 0; offset + 8 <= usable; offset += 8) {
                            uint64_t value = 0;
                            memcpy(&value, chunk.data() + offset, sizeof(value));
                            if (value != target) continue;
                            const uint64_t candidate = pos + offset;
                            try {
                                uint64_t verified = 0;
                                readInto(process, candidate, &verified, sizeof(verified), alive);
                                alive();
                                if (verified == target) {
                                    hits.push_back(candidate);
                                    if (hits.size() >= maxHits) {
                                        cursor = candidate + 8;
                                        hitLimit = true;
                                        break;
                                    }
                                }
                            } catch (const Error& err) {
                                if (std::string_view(err.what()) == "process_exited_or_identity_changed") throw;
                                alive();
                            }
                        }
                        if (hitLimit) break;
                        if (!ok) {
                            // The game released or protected a page meanwhile. Look at the map again, go on after what
                            // was read, and step over a page only when it can't be read by itself.
                            cursor = usable || !onePage ? pos + usable : pos + length;
                            onePage = !usable && !onePage;
                            regionChanged = true;
                            break;
                        }
                        onePage = false;
                        pos += length;
                    }
                    if (hitLimit || timeLimit) break;
                    if (!regionChanged) cursor = regionEnd;
                }
                checkedIdentity();
                const uint64_t elapsedMs = elapsedScanMs();
                const bool complete = !hitLimit && !timeLimit && !queryStopped && cursor >= end;
                // Zero means there is nothing left to search after this slice.
                const uint64_t nextAddress = (hitLimit || timeLimit) && cursor < end ? cursor : 0;
                payloadBuf.clear();
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"vtable_rva\":\"";
                appendHexU64(payloadBuf, vtableRva);
                payloadBuf += "\",\"hits\":[";
                for (size_t i = 0; i < hits.size(); ++i) {
                    if (i) payloadBuf += ',';
                    payloadBuf += '"';
                    appendHexU64(payloadBuf, hits[i]);
                    payloadBuf += '"';
                }
                payloadBuf += "],\"hit_count\":";
                payloadBuf += std::to_string(hits.size());
                payloadBuf += ",\"scanned_bytes\":";
                payloadBuf += std::to_string(scannedBytes);
                payloadBuf += ",\"elapsed_ms\":";
                payloadBuf += std::to_string(elapsedMs);
                payloadBuf += ",\"complete\":";
                payloadBuf += (complete ? "true" : "false");
                payloadBuf += ",\"next_address\":\"";
                appendHexU64(payloadBuf, nextAddress);
                payloadBuf += "\",\"runtime_semantics\":null}";
                emitFast("native_vtable_scan", payloadBuf, true);
                continue;
            }
            if (packet.active) packet.command(commandId);
            if (verb == "chase") {
                if (!packet.active) throw Error("chase_requires_active_packet");
                const ChaseDesc cd = parseChaseJson(parseJson(rest));
                const ChaseResult cr = executeChase(process, cd, base, imageSize, packet, alive);
                payloadBuf.clear();
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ',';
                appendChaseJsonBody(cr, payloadBuf);
                payloadBuf += ",\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
                payloadBuf += packet.pending();
                payloadBuf += '}';
                emitFast("native_pending_chase", payloadBuf, !input.hasPendingLine());
                continue;
            }
            if (verb == "walk_list") {
                if (!packet.active) throw Error("walk_list_requires_active_packet");
                const WalkListDesc wd = parseWalkListJson(parseJson(rest));
                const WalkListResult wr = executeWalkList(process, wd, base, imageSize, packet, alive, false);
                payloadBuf.clear();
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ',';
                appendWalkListJsonBody(wr, payloadBuf);
                payloadBuf += ",\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
                payloadBuf += packet.pending();
                payloadBuf += '}';
                emitFast("native_pending_walk_list", payloadBuf, !input.hasPendingLine());
                continue;
            }
            if (verb == "module") {
                if (!packet.active) throw Error("module_requires_active_packet");
                std::string_view rvaText, sizeText;
                if (!nextAsciiToken(rest, rvaText) || !nextAsciiToken(rest, sizeText) || nextAsciiToken(rest, extra))
                    throw Error("module_requires_rva_and_size");
                const uint64_t rva = parseU64Ascii(rvaText);
                const uint64_t size = parseU64Ascii(sizeText);
                if (!size || size > kMaxReadSize) throw Error("read_size_must_be_1_to_65536");
                if (rva >= imageSize || size > imageSize - rva || base > std::numeric_limits<uint64_t>::max() - rva - size)
                    throw Error("rva_outside_main_image");
                const uint64_t address = base + rva;
                packet.ensure(process, address, static_cast<size_t>(size), "module");
                packet.checkRecordedPages(address, static_cast<size_t>(size),
                    [base](const Region& region) { return region.type == MEM_IMAGE && region.allocation == base; },
                    "rva_mapping_not_main_image");
                unsigned char* const firstBuf = firstReadBuf.data();
                unsigned char* const secondBuf = secondReadBuf.data();
                const size_t readSize = static_cast<size_t>(size);
                const uint64_t qpcStart = qpcNowNs();
                for (unsigned attempt = 0;; ++attempt) {
                    readInto(process, address, firstBuf, readSize, alive);
                    packet.checkTime();
                    readInto(process, address, secondBuf, readSize, alive);
                    packet.checkTime();
                    if (std::memcmp(firstBuf, secondBuf, readSize) == 0) break;
                    if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                        std::vector<unsigned char> firstVec(firstBuf, firstBuf + readSize);
                        std::vector<unsigned char> secondVec(secondBuf, secondBuf + readSize);
                        throw differentReads("module", address, firstVec, secondVec);
                    }
                }
                const uint64_t qpcEnd = qpcNowNs();
                const uint64_t captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
                // Module identity is the anchor. Do not invent a heap owner or
                // imply that an image address establishes an object lifetime.
                payloadBuf.clear();
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"module_base\":";
                payloadBuf += baseHexQuoted;
                payloadBuf += ",\"module_size\":";
                payloadBuf += imageSizeStr;
                payloadBuf += ",\"address\":\"";
                appendHexU64(payloadBuf, address);
                payloadBuf += "\",\"rva\":\"";
                appendHexU64(payloadBuf, rva);
                payloadBuf += "\",\"size\":";
                payloadBuf += std::to_string(size);
                payloadBuf += ",\"capture_window_ns\":";
                payloadBuf += std::to_string(captureWindowNs);
                payloadBuf += ",\"bytes_hex\":\"";
                appendBytesHex(payloadBuf, firstBuf, readSize);
                payloadBuf += "\",\"double_read_equal\":true,\"owner_anchor_checked\":false,\"main_image_mapping_verified\":";
                payloadBuf += (packet.fastMode ? "false" : "true");
                payloadBuf += ",\"mapping_verification_mode\":\"";
                payloadBuf += (packet.fastMode ? "startup_pe_bounds_only" : "virtual_query_page_ledger");
                payloadBuf += "\",\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
                payloadBuf += packet.pending();
                payloadBuf += '}';
                emitFast("native_pending_module_sample", payloadBuf, !input.hasPendingLine());
                continue;
            }
            if (verb == "object") {
                std::string_view address, vtable, field;
                if (!nextAsciiToken(rest, address) || !nextAsciiToken(rest, vtable))
                    throw Error("object_requires_address_vtable_and_fields");
                ObjectRequest request{};
                request.pid = o.pid;
                request.creation = o.creation;
                request.sha = &o.sha;
                request.objectAddress = parseU64Ascii(address);
                request.expectedVtable = parseU64Ascii(vtable);
                request.samples = 1;
                request.interval = 0;
                if (!request.objectAddress) throw Error("object_address_must_be_positive");
                std::array<std::pair<uint64_t, size_t>, 64> fields{};
                size_t fieldCount = 0;
                size_t total = 0;
                while (nextAsciiToken(rest, field)) {
                    const auto separator = field.find(':');
                    if (separator == std::string_view::npos) throw Error("field_requires_offset_colon_size");
                    const auto offset = parseU64Ascii(field.substr(0, separator));
                    const auto size = parseU64Ascii(field.substr(separator + 1));
                    if (offset > 1048576 || !size || size > 4096 || offset + size > 1048576 || fieldCount >= 64) throw Error("field_range_invalid");
                    if (request.objectAddress > std::numeric_limits<uint64_t>::max() - offset - size) throw Error("field_address_overflow");
                    total += static_cast<size_t>(size);
                    if (total > 4096) throw Error("object_snapshot_total_exceeds_4096");
                    fields[fieldCount++] = {offset, static_cast<size_t>(size)};
                }
                if (!fieldCount) throw Error("object_requires_address_vtable_and_fields");
                request.fields = fields.data();
                request.fieldCount = fieldCount;
                const ObjectScratch scratch{&firstReadBuf, &secondReadBuf, &payloadBuf, &emitBuf, &identityFields};
                objectSnapshot(process, request, base, imageSize, packet.active ? alive : checkedIdentity, commandId, packet.active ? &packet : nullptr, !input.hasPendingLine(), &scratch);
                continue;
            }
            if (verb == "module_batch") {
                if (!packet.active) throw Error("module_batch_requires_active_packet");
                struct ModuleReq { uint64_t rva; size_t size; };
                std::array<ModuleReq, 64> reqs{};
                size_t reqCount = 0;
                size_t totalBytes = 0;
                std::string_view token;
                while (nextAsciiToken(rest, token)) {
                    if (reqCount >= 64) throw Error("batch_count_exceeds_64");
                    const auto sep = token.find(':');
                    if (sep == std::string_view::npos || token.find(':', sep + 1) != std::string_view::npos)
                        throw Error("module_batch_item_invalid");
                    const uint64_t rva = parseU64Ascii(token.substr(0, sep));
                    const uint64_t sz = parseU64Ascii(token.substr(sep + 1));
                    if (!sz || sz > kMaxReadSize) throw Error("read_size_must_be_1_to_65536");
                    if (rva >= imageSize || sz > imageSize - rva || base > std::numeric_limits<uint64_t>::max() - rva - sz)
                        throw Error("rva_outside_main_image");
                    totalBytes += static_cast<size_t>(sz);
                    if (totalBytes > kMaxBatchBytes) throw Error("batch_bytes_exceeds_262144");
                    reqs[reqCount++] = {rva, static_cast<size_t>(sz)};
                }
                if (!reqCount) throw Error("module_batch_requires_items");
                payloadBuf.clear();
                payloadBuf.reserve(totalBytes * 2 + reqCount * 4 + 512);
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"module_base\":";
                payloadBuf += baseHexQuoted;
                payloadBuf += ",\"module_size\":";
                payloadBuf += imageSizeStr;
                payloadBuf += ",\"count\":";
                payloadBuf += std::to_string(reqCount);
                payloadBuf += ",\"items\":[";
                unsigned char* const firstBuf = firstReadBuf.data();
                unsigned char* const secondBuf = secondReadBuf.data();
                uint64_t qpcStart = 0;
                for (size_t idx = 0; idx < reqCount; ++idx) {
                    const uint64_t address = base + reqs[idx].rva;
                    const size_t readSize = reqs[idx].size;
                    packet.ensure(process, address, readSize, "module");
                    packet.checkRecordedPages(address, readSize,
                        [base](const Region& region) { return region.type == MEM_IMAGE && region.allocation == base; },
                        "rva_mapping_not_main_image");
                    if (idx == 0) qpcStart = qpcNowNs();
                    for (unsigned attempt = 0;; ++attempt) {
                        readInto(process, address, firstBuf, readSize, alive);
                        readInto(process, address, secondBuf, readSize, alive);
                        if (std::memcmp(firstBuf, secondBuf, readSize) == 0) break;
                        if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                            std::vector<unsigned char> firstVec(firstBuf, firstBuf + readSize);
                            std::vector<unsigned char> secondVec(secondBuf, secondBuf + readSize);
                            throw differentReads("module", address, firstVec, secondVec);
                        }
                    }
                    if (idx) payloadBuf += ',';
                    payloadBuf += '"';
                    appendBytesHex(payloadBuf, firstBuf, readSize);
                    payloadBuf += '"';
                }
                const uint64_t qpcEnd = qpcNowNs();
                const uint64_t captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
                packet.checkTime();
                payloadBuf += "],\"capture_window_ns\":";
                payloadBuf += std::to_string(captureWindowNs);
                payloadBuf += ",\"double_read_equal\":true,\"owner_anchor_checked\":false,\"main_image_mapping_verified\":";
                payloadBuf += (packet.fastMode ? "false" : "true");
                payloadBuf += ",\"mapping_verification_mode\":\"";
                payloadBuf += (packet.fastMode ? "startup_pe_bounds_only" : "virtual_query_page_ledger");
                payloadBuf += "\",\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
                payloadBuf += packet.pending();
                payloadBuf += '}';
                emitFast("native_pending_module_batch_sample", payloadBuf, !input.hasPendingLine());
                continue;
            }
            if (verb == "object_batch") {
                if (!packet.active) throw Error("object_batch_requires_active_packet");
                bool soft = false;
                std::string_view token;
                bool hasToken = nextAsciiToken(rest, token);
                if (hasToken && token.rfind("soft=", 0) == 0) {
                    if (token == "soft=1") soft = true;
                    else if (token == "soft=0") soft = false;
                    else throw Error("object_batch_invalid_option");
                    hasToken = nextAsciiToken(rest, token);
                }
                if (soft && !packet.fastMode) throw Error("object_batch_soft_requires_fast_mode");
                struct ObjectBatchItem {
                    uint64_t address;
                    uint64_t vtRva;
                    size_t fieldBegin;
                    size_t fieldCount;
                    size_t totalBytes;
                };
                std::array<ObjectBatchItem, 64> items{};
                std::array<std::pair<uint64_t, size_t>, 64> allFields{};
                size_t itemCount = 0;
                size_t totalFieldsAll = 0;
                size_t totalBytesAll = 0;
                while (hasToken) {
                    if (itemCount >= 64) throw Error("batch_count_exceeds_64");
                    const auto sep1 = token.find(':');
                    if (sep1 == std::string_view::npos) throw Error("object_batch_item_invalid");
                    const auto sep2 = token.find(':', sep1 + 1);
                    if (sep2 == std::string_view::npos) throw Error("object_batch_item_invalid");
                    const uint64_t objAddr = parseU64Ascii(token.substr(0, sep1));
                    const uint64_t vtRva = parseU64Ascii(token.substr(sep1 + 1, sep2 - sep1 - 1));
                    if (!objAddr) throw Error("object_address_must_be_positive");
                    std::string_view fieldsStr = token.substr(sep2 + 1);
                    if (fieldsStr.empty()) throw Error("object_batch_item_invalid");
                    const size_t fieldBegin = totalFieldsAll;
                    size_t objFields = 0;
                    size_t objBytes = 0;
                    while (!fieldsStr.empty()) {
                        const auto comma = fieldsStr.find(',');
                        const std::string_view pairStr = (comma == std::string_view::npos) ? fieldsStr : fieldsStr.substr(0, comma);
                        const auto fsep = pairStr.find(':');
                        if (fsep == std::string_view::npos || pairStr.find(':', fsep + 1) != std::string_view::npos)
                            throw Error("field_requires_offset_colon_size");
                        const auto fOff = parseU64Ascii(pairStr.substr(0, fsep));
                        const auto fSz = parseU64Ascii(pairStr.substr(fsep + 1));
                        if (fOff > 1048576 || !fSz || fSz > 4096 || fOff + fSz > 1048576 || totalFieldsAll >= 64)
                            throw Error("field_range_invalid");
                        if (objAddr > std::numeric_limits<uint64_t>::max() - fOff - fSz)
                            throw Error("field_address_overflow");
                        objBytes += static_cast<size_t>(fSz);
                        if (objBytes > 4096) throw Error("object_snapshot_total_exceeds_4096");
                        totalBytesAll += static_cast<size_t>(fSz);
                        if (totalBytesAll > kMaxBatchBytes) throw Error("batch_bytes_exceeds_262144");
                        allFields[totalFieldsAll++] = {fOff, static_cast<size_t>(fSz)};
                        ++objFields;
                        if (comma == std::string_view::npos) break;
                        fieldsStr.remove_prefix(comma + 1);
                        if (fieldsStr.empty()) throw Error("object_batch_item_invalid");
                    }
                    items[itemCount++] = {objAddr, vtRva, fieldBegin, objFields, objBytes};
                    hasToken = nextAsciiToken(rest, token);
                }
                if (!itemCount) throw Error("object_batch_requires_items");
                payloadBuf.clear();
                payloadBuf.reserve(totalBytesAll * 2 + totalFieldsAll * 64 + itemCount * 96 + 512);
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"soft\":";
                payloadBuf += (soft ? "true" : "false");
                payloadBuf += ",\"count\":";
                payloadBuf += std::to_string(itemCount);
                payloadBuf += ",\"items\":[";
                unsigned char* const firstSpanPtr = firstReadBuf.data();
                unsigned char* const secondSpanPtr = secondReadBuf.data();
                std::array<unsigned char, 4096> itemFirstOut{};
                std::array<SortedObjectField, 64> sortedFields{};
                std::array<size_t, 64> origResultOffsets{};
                std::array<CoalescedGroup, 64> groups{};
                const uint64_t qpcStart = qpcNowNs();
                for (size_t itemIdx = 0; itemIdx < itemCount; ++itemIdx) {
                    if (itemIdx) payloadBuf += ',';
                    const auto& item = items[itemIdx];
                    try {
                        alive();
                        packet.checkTime();
                        if (item.vtRva >= imageSize || imageSize - item.vtRva < 8)
                            throw Error("object_vtable_rva_outside_image");
                        const uint64_t expectedVt = base + item.vtRva;
                        if (!packet.fastMode) {
                            packet.ensure(process, expectedVt, 8, "vtable");
                            packet.checkRecordedPages(expectedVt, 8,
                                [base](const Region& region) { return region.type == MEM_IMAGE && region.allocation == base; },
                                "object_vtable_mapping_not_main_image");
                            packet.ensure(process, item.address, 8, "object");
                            packet.checkRecordedPages(item.address, 8,
                                [](const Region& region) { return region.type == MEM_PRIVATE; },
                                "object_address_not_private");
                        }
                        auto checkBatchObject = [&]() {
                            alive();
                            packet.checkTime();
                            uint64_t actualVt = 0;
                            readInto(process, item.address, &actualVt, sizeof(actualVt), alive);
                            if (actualVt != expectedVt) throw Error("object_vtable_mismatch");
                        };
                        checkBatchObject();
                        size_t groupCount = 0;
                        size_t maxSpanSize = 0;
                        size_t totalItemBytes = 0;
                        coalesceObjectFields(item.address, allFields.data() + item.fieldBegin, item.fieldCount,
                            sortedFields, origResultOffsets, groups, groupCount, maxSpanSize, totalItemBytes);
                        for (size_t g = 0; g < groupCount; ++g) {
                            const auto& grp = groups[g];
                            const uint64_t spanAddr = item.address + grp.startOffset;
                            packet.ensure(process, spanAddr, grp.spanSize, "object_field");
                            auto allGroupFieldsEqual = [&]() -> bool {
                                if (std::memcmp(firstSpanPtr, secondSpanPtr, grp.spanSize) == 0) return true;
                                for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                                    const auto& sf = sortedFields[k];
                                    const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                                    if (std::memcmp(firstSpanPtr + rel, secondSpanPtr + rel, sf.size) != 0) return false;
                                }
                                return true;
                            };
                            auto firstDifferingField = [&]() -> size_t {
                                size_t bestIdx = std::numeric_limits<size_t>::max();
                                for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                                    const auto& sf = sortedFields[k];
                                    const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                                    if (std::memcmp(firstSpanPtr + rel, secondSpanPtr + rel, sf.size) != 0) {
                                        bestIdx = std::min(bestIdx, sf.origIndex);
                                    }
                                }
                                return bestIdx;
                            };
                            for (unsigned attempt = 0;; ++attempt) {
                                readInto(process, spanAddr, firstSpanPtr, grp.spanSize, alive);
                                checkBatchObject();
                                readInto(process, spanAddr, secondSpanPtr, grp.spanSize, alive);
                                checkBatchObject();
                                if (allGroupFieldsEqual()) break;
                                if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                                    const size_t diffOrig = firstDifferingField();
                                    const auto& diffField = allFields[item.fieldBegin + diffOrig];
                                    size_t diffRel = 0;
                                    for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                                        if (sortedFields[k].origIndex == diffOrig) {
                                            diffRel = static_cast<size_t>(sortedFields[k].offset - grp.startOffset);
                                            break;
                                        }
                                    }
                                    std::vector<unsigned char> firstVec(firstSpanPtr + diffRel, firstSpanPtr + diffRel + diffField.second);
                                    std::vector<unsigned char> secondVec(secondSpanPtr + diffRel, secondSpanPtr + diffRel + diffField.second);
                                    throw differentReads("object_field", item.address + diffField.first, firstVec, secondVec, false);
                                }
                            }
                            for (size_t k = grp.sortedBegin; k < grp.sortedEnd; ++k) {
                                const auto& sf = sortedFields[k];
                                const size_t rel = static_cast<size_t>(sf.offset - grp.startOffset);
                                std::memcpy(itemFirstOut.data() + sf.resultOffset, firstSpanPtr + rel, sf.size);
                            }
                        }
                        packet.anchor(process, item.address, expectedVt);
                        payloadBuf += "{\"ok\":true,\"error\":null,\"object_address\":\"";
                        appendHexU64(payloadBuf, item.address);
                        payloadBuf += "\",\"vtable_rva\":\"";
                        appendHexU64(payloadBuf, item.vtRva);
                        payloadBuf += "\",\"fields\":[";
                        for (size_t fIdx = 0; fIdx < item.fieldCount; ++fIdx) {
                            if (fIdx) payloadBuf += ',';
                            const auto& field = allFields[item.fieldBegin + fIdx];
                            const size_t resOff = origResultOffsets[fIdx];
                            payloadBuf += "{\"offset\":\"";
                            appendHexU64(payloadBuf, field.first);
                            payloadBuf += "\",\"size\":";
                            payloadBuf += std::to_string(field.second);
                            payloadBuf += ",\"first_hex\":\"";
                            appendBytesHex(payloadBuf, itemFirstOut.data() + resOff, field.second);
                            payloadBuf += "\",\"stable\":true,\"error\":null}";
                        }
                        payloadBuf += "]}";
                    } catch (const Error& itemErr) {
                        const std::string_view reason(itemErr.what());
                        const bool itemSoftRecoverable = soft
                            && (reason == "object_vtable_mismatch"
                                || reason == "object_address_not_private"
                                || reason == "range_not_readable"
                                || reason == "read_failed_or_partial"
                                || reason == "unstable_double_read"
                                || reason == "object_vtable_rva_outside_image");
                        if (!itemSoftRecoverable) throw;
                        payloadBuf += "{\"ok\":false,\"error\":";
                        payloadBuf += quote(itemErr.what());
                        payloadBuf += ",\"fields\":[]}";
                    }
                }
                const uint64_t qpcEnd = qpcNowNs();
                const uint64_t captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
                packet.checkTime();
                payloadBuf += "],\"capture_window_ns\":";
                payloadBuf += std::to_string(captureWindowNs);
                payloadBuf += ",\"vtable_checked_per_field\":true,\"atomic_snapshot\":false,\"candidate_only\":true,\"owner_proven\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null,\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += '"';
                payloadBuf += packet.pending();
                payloadBuf += '}';
                emitFast("native_pending_object_batch", payloadBuf, !input.hasPendingLine());
                continue;
            }
            if (verb == "read_batch_soft") {
                if (!packet.active) throw Error("read_batch_soft_requires_active_packet");
                if (!packet.fastMode) throw Error("read_batch_soft_requires_fast_mode");
                struct SoftReadReq { uint64_t address, slot, owner, span; size_t size, outOffset, ownerIdx; };
                std::array<SoftReadReq, 64> reqs{};
                std::array<std::pair<uint64_t, uint64_t>, 64> uniqueOwners{};
                size_t uniqueCount = 0;
                size_t reqCount = 0;
                size_t totalBytes = 0;
                std::string_view token;
                while (nextAsciiToken(rest, token)) {
                    if (reqCount >= 64) throw Error("batch_count_exceeds_64");
                    std::array<uint64_t, 5> vals{};
                    size_t pos = 0;
                    for (size_t part = 0; part < 5; ++part) {
                        const auto next = (part < 4) ? token.find(':', pos) : std::string_view::npos;
                        if (part < 4 && next == std::string_view::npos) throw Error("read_batch_item_invalid");
                        if (part == 4 && token.find(':', pos) != std::string_view::npos) throw Error("read_batch_item_invalid");
                        const auto piece = (part < 4) ? token.substr(pos, next - pos) : token.substr(pos);
                        vals[part] = parseU64Ascii(piece);
                        pos = next + 1;
                    }
                    const uint64_t address = vals[0], sz = vals[1], slot = vals[2], owner = vals[3], span = vals[4];
                    if (!sz || sz > kMaxReadSize) throw Error("read_size_must_be_1_to_65536");
                    if (!address || !slot || !owner || !span || span > kMaxOwnerSpan || address < owner || address - owner > span || sz > span - (address - owner))
                        throw Error("absolute_read_requires_bounded_owner_anchor");
                    if (address > std::numeric_limits<uint64_t>::max() - sz) throw Error("invalid_read_range");
                    if (totalBytes + static_cast<size_t>(sz) > kMaxBatchBytes) throw Error("batch_bytes_exceeds_262144");
                    const auto ownerPair = std::make_pair(slot, owner);
                    size_t ownerIdx = uniqueCount;
                    for (size_t u = 0; u < uniqueCount; ++u) {
                        if (uniqueOwners[u] == ownerPair) { ownerIdx = u; break; }
                    }
                    if (ownerIdx == uniqueCount) uniqueOwners[uniqueCount++] = ownerPair;
                    reqs[reqCount++] = {address, slot, owner, span, static_cast<size_t>(sz), totalBytes, ownerIdx};
                    totalBytes += static_cast<size_t>(sz);
                }
                if (!reqCount) throw Error("read_batch_requires_items");
                std::vector<unsigned char> softBytesBuf(totalBytes);
                std::array<bool, 64> ownerOk{};
                std::array<const char*, 64> ownerErr{};
                std::array<bool, 64> itemOk{};
                std::array<std::string, 64> itemErr{};
                for (size_t u = 0; u < uniqueCount; ++u) ownerOk[u] = true;
                unsigned char* const firstBuf = firstReadBuf.data();
                unsigned char* const secondBuf = secondReadBuf.data();
                const uint64_t qpcStart = qpcNowNs();
                for (size_t u = 0; u < uniqueCount; ++u) {
                    packet.checkTime();
                    try {
                        uint64_t currentOwner = 0;
                        readInto(process, uniqueOwners[u].first, &currentOwner, sizeof(currentOwner), alive);
                        if (currentOwner != uniqueOwners[u].second) {
                            ownerOk[u] = false;
                            ownerErr[u] = "owner_anchor_mismatch";
                        }
                    } catch (const Error& ownerE) {
                        if (std::string_view(ownerE.what()) != "read_failed_or_partial") throw;
                        ownerOk[u] = false;
                        ownerErr[u] = "read_failed_or_partial";
                    }
                }
                for (size_t idx = 0; idx < reqCount; ++idx) {
                    packet.checkTime();
                    const auto& rq = reqs[idx];
                    if (!ownerOk[rq.ownerIdx]) {
                        itemOk[idx] = false;
                        itemErr[idx] = ownerErr[rq.ownerIdx];
                        continue;
                    }
                    try {
                        for (unsigned attempt = 0;; ++attempt) {
                            if (attempt > 0) {
                                uint64_t currentOwner = 0;
                                readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                                if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                            }
                            readInto(process, rq.address, firstBuf, rq.size, alive);
                            if (attempt > 0) {
                                uint64_t currentOwner = 0;
                                readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                                if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                            }
                            readInto(process, rq.address, secondBuf, rq.size, alive);
                            if (attempt > 0) {
                                uint64_t currentOwner = 0;
                                readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                                if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                            }
                            if (std::memcmp(firstBuf, secondBuf, rq.size) == 0) {
                                std::memcpy(softBytesBuf.data() + rq.outOffset, firstBuf, rq.size);
                                itemOk[idx] = true;
                                break;
                            }
                            if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                                itemOk[idx] = false;
                                itemErr[idx] = "unstable_double_read";
                                break;
                            }
                        }
                    } catch (const Error& itemE) {
                        const std::string_view reason(itemE.what());
                        if (reason == "owner_anchor_mismatch") {
                            itemOk[idx] = false;
                            itemErr[idx] = "owner_anchor_mismatch";
                        } else if (reason == "read_failed_or_partial") {
                            itemOk[idx] = false;
                            itemErr[idx] = "read_failed_or_partial";
                        } else if (reason == "range_not_readable") {
                            itemOk[idx] = false;
                            itemErr[idx] = "range_not_readable";
                        } else {
                            throw;
                        }
                    }
                }
                for (size_t u = 0; u < uniqueCount; ++u) {
                    bool anyOk = false;
                    for (size_t idx = 0; idx < reqCount; ++idx) {
                        if (reqs[idx].ownerIdx == u && itemOk[idx]) { anyOk = true; break; }
                    }
                    if (!anyOk) continue;
                    packet.checkTime();
                    try {
                        uint64_t currentOwner = 0;
                        readInto(process, uniqueOwners[u].first, &currentOwner, sizeof(currentOwner), alive);
                        if (currentOwner != uniqueOwners[u].second) {
                            ownerOk[u] = false;
                            ownerErr[u] = "owner_anchor_mismatch";
                        }
                    } catch (const Error& ownerE) {
                        if (std::string_view(ownerE.what()) != "read_failed_or_partial") throw;
                        ownerOk[u] = false;
                        ownerErr[u] = "read_failed_or_partial";
                    }
                    if (!ownerOk[u]) {
                        for (size_t idx = 0; idx < reqCount; ++idx) {
                            if (reqs[idx].ownerIdx == u && itemOk[idx]) {
                                itemOk[idx] = false;
                                itemErr[idx] = ownerErr[u];
                            }
                        }
                    }
                }
                const uint64_t qpcEnd = qpcNowNs();
                const uint64_t captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
                for (size_t idx = 0; idx < reqCount; ++idx) {
                    if (!itemOk[idx]) continue;
                    try {
                        packet.anchor(process, reqs[idx].slot, reqs[idx].owner);
                    } catch (const Error& anchorE) {
                        if (std::string_view(anchorE.what()) != "packet_anchor_changed") throw;
                        itemOk[idx] = false;
                        itemErr[idx] = "packet_anchor_changed";
                    }
                }
                packet.checkTime();
                payloadBuf.clear();
                payloadBuf.reserve(totalBytes * 2 + reqCount * 48 + 512);
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"count\":";
                payloadBuf += std::to_string(reqCount);
                payloadBuf += ",\"items\":[";
                for (size_t idx = 0; idx < reqCount; ++idx) {
                    if (idx) payloadBuf += ',';
                    if (itemOk[idx]) {
                        payloadBuf += "{\"ok\":true,\"bytes_hex\":\"";
                        appendBytesHex(payloadBuf, softBytesBuf.data() + reqs[idx].outOffset, reqs[idx].size);
                        payloadBuf += "\"}";
                    } else {
                        payloadBuf += "{\"ok\":false,\"error\":";
                        payloadBuf += quote(itemErr[idx].empty() ? "read_failed_or_partial" : itemErr[idx]);
                        payloadBuf += '}';
                    }
                }
                payloadBuf += "],\"capture_window_ns\":";
                payloadBuf += std::to_string(captureWindowNs);
                payloadBuf += ",\"double_read_equal\":true,\"owner_anchor_checked\":true,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
                payloadBuf += packet.pending();
                payloadBuf += ",\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false}";
                emitFast("native_pending_batch_soft_sample", payloadBuf, !input.hasPendingLine());
                continue;
            }
            if (verb == "read_batch") {
                if (!packet.active) throw Error("read_batch_requires_active_packet");
                bool singleRead = false;
                std::string_view token;
                bool hasToken = nextAsciiToken(rest, token);
                if (hasToken && token.rfind("single=", 0) == 0) {
                    if (token == "single=1") singleRead = true;
                    else if (token == "single=0") singleRead = false;
                    else throw Error("read_batch_invalid_option");
                    hasToken = nextAsciiToken(rest, token);
                }
                if (singleRead && !packet.fastMode) throw Error("single_read_requires_fast_mode");
                struct ReadReq { uint64_t address, slot, owner, span; size_t size; };
                std::array<ReadReq, 64> reqs{};
                size_t reqCount = 0;
                size_t totalBytes = 0;
                while (hasToken) {
                    if (reqCount >= 64) throw Error("batch_count_exceeds_64");
                    std::array<uint64_t, 5> vals{};
                    size_t pos = 0;
                    for (size_t part = 0; part < 5; ++part) {
                        const auto next = (part < 4) ? token.find(':', pos) : std::string_view::npos;
                        if (part < 4 && next == std::string_view::npos) throw Error("read_batch_item_invalid");
                        if (part == 4 && token.find(':', pos) != std::string_view::npos) throw Error("read_batch_item_invalid");
                        const auto piece = (part < 4) ? token.substr(pos, next - pos) : token.substr(pos);
                        vals[part] = parseU64Ascii(piece);
                        pos = next + 1;
                    }
                    const uint64_t address = vals[0], sz = vals[1], slot = vals[2], owner = vals[3], span = vals[4];
                    if (!sz || sz > kMaxReadSize) throw Error("read_size_must_be_1_to_65536");
                    if (singleRead && sz > 64) throw Error("single_read_size_exceeds_64");
                    if (!address || !slot || !owner || !span || span > kMaxOwnerSpan || address < owner || address - owner > span || sz > span - (address - owner))
                        throw Error("absolute_read_requires_bounded_owner_anchor");
                    if (address > std::numeric_limits<uint64_t>::max() - sz) throw Error("invalid_read_range");
                    totalBytes += static_cast<size_t>(sz);
                    if (totalBytes > kMaxBatchBytes) throw Error("batch_bytes_exceeds_262144");
                    reqs[reqCount++] = {address, slot, owner, span, static_cast<size_t>(sz)};
                    hasToken = nextAsciiToken(rest, token);
                }
                if (!reqCount) throw Error("read_batch_requires_items");
                payloadBuf.clear();
                payloadBuf.reserve(totalBytes * 2 + reqCount * 4 + 512);
                payloadBuf += "{\"command_id\":";
                payloadBuf += std::to_string(commandId);
                payloadBuf += ',';
                payloadBuf += identityFields;
                payloadBuf += ",\"count\":";
                payloadBuf += std::to_string(reqCount);
                payloadBuf += ",\"items\":[";
                unsigned char* const firstBuf = firstReadBuf.data();
                unsigned char* const secondBuf = secondReadBuf.data();
                for (size_t idx = 0; idx < reqCount; ++idx) {
                    const auto& rq = reqs[idx];
                    packet.anchor(process, rq.slot, rq.owner);
                    packet.ensure(process, rq.address, rq.size, "data");
                }
                uint64_t qpcStart = 0;
                uint64_t qpcEnd = 0;
                if (packet.fastMode) {
                    std::array<std::pair<uint64_t, uint64_t>, 64> uniqueOwners{};
                    size_t uniqueCount = 0;
                    for (size_t idx = 0; idx < reqCount; ++idx) {
                        const auto pair = std::make_pair(reqs[idx].slot, reqs[idx].owner);
                        bool seen = false;
                        for (size_t u = 0; u < uniqueCount; ++u) {
                            if (uniqueOwners[u] == pair) { seen = true; break; }
                        }
                        if (!seen) uniqueOwners[uniqueCount++] = pair;
                    }
                    qpcStart = qpcNowNs();
                    for (size_t u = 0; u < uniqueCount; ++u) {
                        uint64_t currentOwner = 0;
                        readInto(process, uniqueOwners[u].first, &currentOwner, sizeof(currentOwner), alive);
                        if (currentOwner != uniqueOwners[u].second) throw Error("owner_anchor_mismatch");
                    }
                    for (size_t idx = 0; idx < reqCount; ++idx) {
                        const auto& rq = reqs[idx];
                        if (singleRead) {
                            readInto(process, rq.address, firstBuf, rq.size, alive);
                        } else {
                            for (unsigned attempt = 0;; ++attempt) {
                                if (attempt > 0) {
                                    uint64_t currentOwner = 0;
                                    readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                                    if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                                }
                                readInto(process, rq.address, firstBuf, rq.size, alive);
                                if (attempt > 0) {
                                    uint64_t currentOwner = 0;
                                    readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                                    if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                                }
                                readInto(process, rq.address, secondBuf, rq.size, alive);
                                if (attempt > 0) {
                                    uint64_t currentOwner = 0;
                                    readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                                    if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                                }
                                if (std::memcmp(firstBuf, secondBuf, rq.size) == 0) break;
                                if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                                    std::vector<unsigned char> firstVec(firstBuf, firstBuf + rq.size);
                                    std::vector<unsigned char> secondVec(secondBuf, secondBuf + rq.size);
                                    throw differentReads("data", rq.address, firstVec, secondVec);
                                }
                            }
                        }
                        if (idx) payloadBuf += ',';
                        payloadBuf += '"';
                        appendBytesHex(payloadBuf, firstBuf, rq.size);
                        payloadBuf += '"';
                    }
                    for (size_t u = 0; u < uniqueCount; ++u) {
                        uint64_t currentOwner = 0;
                        readInto(process, uniqueOwners[u].first, &currentOwner, sizeof(currentOwner), alive);
                        if (currentOwner != uniqueOwners[u].second) throw Error("owner_anchor_mismatch");
                    }
                    qpcEnd = qpcNowNs();
                } else {
                    qpcStart = qpcNowNs();
                    for (size_t idx = 0; idx < reqCount; ++idx) {
                        const auto& rq = reqs[idx];
                        auto checkBatchOwner = [&]() {
                            uint64_t currentOwner = 0;
                            readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                            if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                        };
                        for (unsigned attempt = 0;; ++attempt) {
                            checkBatchOwner();
                            readInto(process, rq.address, firstBuf, rq.size, alive);
                            checkBatchOwner();
                            readInto(process, rq.address, secondBuf, rq.size, alive);
                            checkBatchOwner();
                            if (std::memcmp(firstBuf, secondBuf, rq.size) == 0) break;
                            if (attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                                std::vector<unsigned char> firstVec(firstBuf, firstBuf + rq.size);
                                std::vector<unsigned char> secondVec(secondBuf, secondBuf + rq.size);
                                throw differentReads("data", rq.address, firstVec, secondVec);
                            }
                        }
                        if (idx) payloadBuf += ',';
                        payloadBuf += '"';
                        appendBytesHex(payloadBuf, firstBuf, rq.size);
                        payloadBuf += '"';
                    }
                    qpcEnd = qpcNowNs();
                }
                const uint64_t captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
                packet.checkTime();
                payloadBuf += "],\"capture_window_ns\":";
                payloadBuf += std::to_string(captureWindowNs);
                if (singleRead) {
                    payloadBuf += ",\"single_read\":true,\"double_read_equal\":false,\"torn_read_possible\":true";
                } else {
                    payloadBuf += ",\"double_read_equal\":true";
                }
                payloadBuf += ",\"owner_anchor_checked\":true,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
                payloadBuf += packet.pending();
                payloadBuf += ",\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false}";
                emitFast("native_pending_batch_sample", payloadBuf, !input.hasPendingLine());
                continue;
            }
            if (verb != "read" && verb != "read_single") throw Error("unknown_server_command");
            const bool singleReadCmd = (verb == "read_single");
            if (singleReadCmd) {
                if (!packet.active) throw Error("single_read_requires_active_packet");
                if (!packet.fastMode) throw Error("single_read_requires_fast_mode");
            }
            for (auto& argument : arguments) if (!nextAsciiToken(rest, argument)) throw Error("read_requires_five_arguments");
            if (nextAsciiToken(rest, extra)) throw Error("unexpected_server_argument");
            std::array<uint64_t, 5> values{};
            for (size_t index = 0; index < arguments.size(); ++index) values[index] = parseU64Ascii(arguments[index]);
            const uint64_t address = values[0], size = values[1], slot = values[2], owner = values[3], span = values[4];
            if (!size || size > kMaxReadSize) throw Error("read_size_must_be_1_to_65536");
            if (singleReadCmd && size > 64) throw Error("single_read_size_exceeds_64");
            if (!address || !slot || !owner || !span || span > kMaxOwnerSpan || address < owner || address - owner > span || size > span - (address - owner)) throw Error("absolute_read_requires_bounded_owner_anchor");
            if (address > std::numeric_limits<uint64_t>::max() - size) throw Error("invalid_read_range");
            std::vector<Region> mapping;
            if (packet.active) {
                packet.anchor(process, slot, owner);
                packet.ensure(process, address, static_cast<size_t>(size), "data");
            } else {
                mapping = regions(process, slot, 8);
                if (!covered(mapping, address, static_cast<size_t>(size))) {
                    for (const auto& region : regions(process, address, static_cast<size_t>(size)))
                        if (std::find(mapping.begin(), mapping.end(), region) == mapping.end()) mapping.push_back(region);
                }
            }
            auto checkOwner = [&]() {
                uint64_t current = 0;
                readInto(process, slot, &current, sizeof(current), alive);
                if (current != owner) throw Error("owner_anchor_mismatch");
            };
            unsigned char* const firstBuf = firstReadBuf.data();
            unsigned char* const secondBuf = secondReadBuf.data();
            const size_t readSize = static_cast<size_t>(size);
            const uint64_t qpcStart = qpcNowNs();
            if (singleReadCmd) {
                checkOwner();
                readInto(process, address, firstBuf, readSize, alive);
                checkOwner();
            } else {
                for (unsigned attempt = 0;; ++attempt) {
                    checkOwner();
                    readInto(process, address, firstBuf, readSize, alive);
                    checkOwner();
                    readInto(process, address, secondBuf, readSize, alive);
                    checkOwner();
                    if (std::memcmp(firstBuf, secondBuf, readSize) == 0) break;
                    if (!packet.active || attempt >= kMaxDoubleReadRetries || packet.elapsed() >= packet.maximumMilliseconds) {
                        std::vector<unsigned char> firstVec(firstBuf, firstBuf + readSize);
                        std::vector<unsigned char> secondVec(secondBuf, secondBuf + readSize);
                        throw differentReads("data", address, firstVec, secondVec);
                    }
                }
            }
            const uint64_t qpcEnd = qpcNowNs();
            const uint64_t captureWindowNs = qpcEnd >= qpcStart ? qpcEnd - qpcStart : 0;
            if (!packet.active) {
                alive();
                revalidateRegions(process, mapping, "served_after_sample");
            }
            if (!packet.active && !sameFile(identity, fileInfo(imageFile))) throw Error("image_file_identity_changed");
            packet.checkTime();
            payloadBuf.clear();
            payloadBuf += "{\"command_id\":";
            payloadBuf += std::to_string(commandId);
            payloadBuf += ',';
            payloadBuf += identityFields;
            payloadBuf += ",\"address\":\"";
            appendHexU64(payloadBuf, address);
            payloadBuf += "\",\"size\":";
            payloadBuf += std::to_string(size);
            payloadBuf += ",\"capture_window_ns\":";
            payloadBuf += std::to_string(captureWindowNs);
            payloadBuf += ",\"bytes_hex\":\"";
            appendBytesHex(payloadBuf, firstBuf, readSize);
            if (singleReadCmd) {
                payloadBuf += "\",\"single_read\":true,\"double_read_equal\":false,\"torn_read_possible\":true,\"owner_address\":\"";
            } else {
                payloadBuf += "\",\"double_read_equal\":true,\"owner_address\":\"";
            }
            appendHexU64(payloadBuf, slot);
            payloadBuf += "\",\"expected_owner\":\"";
            appendHexU64(payloadBuf, owner);
            payloadBuf += "\",\"owner_anchor_checked\":true,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
            if (packet.active) {
                payloadBuf += packet.pending();
                payloadBuf += ",\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false";
            }
            payloadBuf += '}';
            emitFast(packet.active ? "native_pending_sample" : "native_sample", payloadBuf, packet.active ? !input.hasPendingLine() : true);
        } catch (const Error& error) {
            commandId = nextCommand;
            const std::string reason = error.what();
            const bool fastRecoverable = packet.active && packet.fastMode
                && isFastRecoverableReason(reason, commandReceived);
            if (fastRecoverable) {
                try {
                    checkedIdentity();
                    const uint64_t discardedId = packet.id;
                    const uint64_t discardedCommands = packet.commands;
                    packet.reset();
                    payloadBuf.clear();
                    payloadBuf += "{\"command_id\":";
                    payloadBuf += std::to_string(commandId);
                    payloadBuf += ',';
                    payloadBuf += identityFields;
                    payloadBuf += ",\"packet_id\":";
                    payloadBuf += std::to_string(discardedId);
                    payloadBuf += ",\"commands\":";
                    payloadBuf += std::to_string(discardedCommands);
                    payloadBuf += ",\"reason\":";
                    payloadBuf += quote(reason);
                    payloadBuf += ",\"packet_invalidated\":true,\"pending\":false,\"validated\":false"
                                  ",\"product_eligible\":false,\"atomic_snapshot\":false,\"aba_excluded\":false,\"runtime_semantics\":null}";
                    emitFast("native_packet_discarded", payloadBuf, true);
                    continue;
                } catch (const Error& idError) {
                    emit("native_error", "{\"command_id\":" + std::to_string(commandId) + ",\"reason\":" + quote(idError.what()) + ",\"win32_error\":" + std::to_string(idError.win32) + ",\"terminal\":true,\"packet_id\":" + std::to_string(packet.id) + ",\"packet_invalidated\":true,\"pending\":false,\"validated\":false,\"product_eligible\":false,\"atomic_snapshot\":false,\"aba_excluded\":false,\"runtime_semantics\":null}");
                    input.close();
                    return 2;
                }
            }
            const bool terminal = packet.active || reason == "process_exited_or_identity_changed" || reason == "image_file_identity_changed"
                || reason == "server_input_wait_failed" || reason == "server_input_signal_failed" || reason == "server_input_read_failed";
            emit("native_error", "{\"command_id\":" + std::to_string(commandId) + ",\"reason\":" + quote(error.what()) + ",\"win32_error\":" + std::to_string(error.win32) + ",\"terminal\":" + (terminal ? "true" : "false") + (packet.active ? ",\"packet_id\":" + std::to_string(packet.id) + ",\"packet_invalidated\":true,\"pending\":false,\"validated\":false,\"product_eligible\":false,\"atomic_snapshot\":false,\"aba_excluded\":false" : "") + anchorMismatchField(error) + error.diagnosticField() + ",\"runtime_semantics\":null}");
            if (terminal) { input.close(); return 2; }
        }
    }
    if (!input.close()) throw Error("server_input_reader_shutdown_failed");
    emit("native_server_stopped", "{\"commands\":" + std::to_string(commandsServed) + ",\"runtime_semantics\":null}");
    return 0;
}
int collect(const Options& o) {
    const auto identityBegan = std::chrono::steady_clock::now();
    Handle process(OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | SYNCHRONIZE, FALSE, o.pid));
    require(process.value != nullptr, "open_process_failed");
    auto alive = [&]() { Measure measured(metrics.alive); if (WaitForSingleObject(process, 0) != WAIT_TIMEOUT || creationTime(process) != o.creation) throw Error("process_exited_or_identity_changed"); };
    alive();
    std::wstring path(32768, L'\0'); DWORD pathSize = static_cast<DWORD>(path.size());
    require(QueryFullProcessImageNameW(process, 0, path.data(), &pathSize) != 0, "process_image_path_failed"); path.resize(pathSize);
    Handle expected(CreateFileW(o.path.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, nullptr));
    require(expected.value != INVALID_HANDLE_VALUE, "expected_image_open_failed");
    Handle actual(CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr));
    require(actual.value != INVALID_HANDLE_VALUE, "process_image_open_failed");
    const auto identity = fileInfo(expected);
    const auto expectedFinalPath = finalPath(expected);
    const auto actualFinalPath = finalPath(actual);
    if (expectedFinalPath != actualFinalPath || !sameFile(identity, fileInfo(actual))) throw Error("image_path_or_file_identity_mismatch");
    const auto hash = sha256(expected);
    if (hash != o.sha) throw Error("image_sha256_mismatch");
    if (!sameFile(identity, fileInfo(expected))) throw Error("image_changed_during_hash");
    Handle snapshot(CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, o.pid));
    require(snapshot.value != INVALID_HANDLE_VALUE, "module_snapshot_failed");
    MODULEENTRY32W entry{}; entry.dwSize = sizeof(entry);
    require(Module32FirstW(snapshot, &entry) != 0, "main_module_missing");
    Handle moduleFile(CreateFileW(entry.szExePath, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr));
    require(moduleFile.value != INVALID_HANDLE_VALUE, "main_module_file_failed");
    if (finalPath(moduleFile) != expectedFinalPath || !sameFile(identity, fileInfo(moduleFile))) throw Error("main_module_identity_mismatch");
    const uint64_t base = reinterpret_cast<uint64_t>(entry.modBaseAddr);
    auto header = read(process, base, 4096, "image_header");
    IMAGE_DOS_HEADER dos{}; memcpy(&dos, header.data(), sizeof(dos));
    if (dos.e_magic != IMAGE_DOS_SIGNATURE || dos.e_lfanew < 0 || static_cast<size_t>(dos.e_lfanew) > header.size() - sizeof(IMAGE_NT_HEADERS64)) throw Error("remote_pe_header_invalid");
    IMAGE_NT_HEADERS64 pe{}; memcpy(&pe, header.data() + dos.e_lfanew, sizeof(pe));
    if (pe.Signature != IMAGE_NT_SIGNATURE || pe.FileHeader.Machine != IMAGE_FILE_MACHINE_AMD64 || pe.OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR64_MAGIC || pe.OptionalHeader.SizeOfImage != entry.modBaseSize) throw Error("remote_pe_identity_invalid");
    LARGE_INTEGER zero{}; require(SetFilePointerEx(expected, zero, nullptr, FILE_BEGIN) != 0, "image_header_seek_failed");
    std::vector<unsigned char> diskHeader(4096); DWORD n = 0;
    require(ReadFile(expected, diskHeader.data(), static_cast<DWORD>(diskHeader.size()), &n, nullptr) != 0 && n == diskHeader.size(), "image_header_read_failed");
    IMAGE_NT_HEADERS64 diskPe{};
    memcpy(&diskPe, diskHeader.data() + dos.e_lfanew, sizeof(diskPe));
    if (pe.OptionalHeader.ImageBase != base && pe.OptionalHeader.ImageBase != diskPe.OptionalHeader.ImageBase) throw Error("remote_image_base_inconsistent");
    // The owned-process fixture demonstrated a relocated optional ImageBase.
    // Normalize only that observed field; validate it against both legal bases.
    const size_t imageBaseOffset = static_cast<size_t>(dos.e_lfanew) + offsetof(IMAGE_NT_HEADERS64, OptionalHeader) + offsetof(IMAGE_OPTIONAL_HEADER64, ImageBase);
    std::copy_n(diskHeader.begin() + imageBaseOffset, sizeof(uint64_t), header.begin() + imageBaseOffset);
    const size_t headerLength = std::min<size_t>(pe.OptionalHeader.SizeOfHeaders, header.size());
    if (!headerLength) throw Error("remote_headers_do_not_match_disk");
    const auto mismatch = std::mismatch(header.begin(), header.begin() + headerLength, diskHeader.begin());
    if (mismatch.first != header.begin() + headerLength) throw Error("remote_headers_do_not_match_disk_at_" + hex(static_cast<uint64_t>(mismatch.first - header.begin())));
    alive();
    metrics.identity.calls = 1;
    metrics.identity.nanoseconds = static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now() - identityBegan).count());
    emit("native_identity", "{\"pid\":" + std::to_string(o.pid) + ",\"creation_filetime\":" + quote(std::to_string(o.creation)) + ",\"image_path\":" + quote(utf8(actualFinalPath)) + ",\"image_sha256\":" + quote(hash) + ",\"module_base\":" + quote(hex(base)) + ",\"module_size\":" + std::to_string(entry.modBaseSize) + ",\"file_id\":" + quote(hex((static_cast<uint64_t>(identity.nFileIndexHigh) << 32) | identity.nFileIndexLow)) + ",\"volume_serial\":" + std::to_string(identity.dwVolumeSerialNumber) + ",\"identity_scope\":\"disk_file_and_remote_pe_headers\",\"runtime_semantics\":null}");
    if (o.serve) return serveReads(process, o, expected, identity, base, entry.modBaseSize, alive);
    if (!o.scanVtables.empty()) { scanCandidates(process, o, base, entry.modBaseSize, alive); return 0; }
    if (o.hasObject) {
        const ObjectRequest request{o.pid, o.creation, &o.sha, o.objectAddress, o.expectedVtable, o.samples, o.interval, o.fields.data(), o.fields.size()};
        objectSnapshot(process, request, base, entry.modBaseSize, alive);
        return 0;
    }
    if (!o.hasRva && !o.hasAddress) return 0;
    if (o.hasRva && (o.rva >= entry.modBaseSize || o.size > entry.modBaseSize - o.rva)) throw Error("rva_outside_main_image");
    const uint64_t address = o.hasRva ? base + o.rva : o.address;
    auto checkOwner = [&]() { if (o.hasAddress && readOwner(process, o.ownerSlot) != o.owner) throw Error("owner_anchor_mismatch"); };
    for (unsigned sample = 0; sample < o.samples; ++sample) {
        alive(); checkOwner();
        const auto mapping = regions(process, address, o.size);
        if (o.hasRva) for (const auto& region : mapping) if (region.type != MEM_IMAGE || region.allocation != base) throw Error("rva_mapping_not_main_image");
        const char* target = o.hasRva ? "module" : "data";
        const auto first = read(process, address, o.size, target);
        checkOwner();
        const auto second = read(process, address, o.size, target);
        checkOwner(); alive();
        compareRegions(mapping, regions(process, address, o.size), "direct_after_sample", target, address, o.size);
        if (first != second) throw differentReads(target, address, first, second);
        if (!sameFile(identity, fileInfo(expected))) throw Error("image_file_identity_changed");
        emit("native_sample", "{\"pid\":" + std::to_string(o.pid) + ",\"creation_filetime\":" + quote(std::to_string(o.creation)) + ",\"build_id\":" + quote(hash) + ",\"sample\":" + std::to_string(sample + 1) + ",\"address\":" + quote(hex(address)) + ",\"rva\":" + (o.hasRva ? quote(hex(o.rva)) : "null") + ",\"size\":" + std::to_string(o.size) + ",\"bytes_hex\":" + quote(bytesHex(first)) + ",\"double_read_equal\":true,\"owner_anchor_checked\":" + (o.hasAddress ? "true" : "false") + ",\"object_lifetime\":\"unproven\",\"runtime_semantics\":null}");
        if (sample + 1 < o.samples && o.interval) {
            if (WaitForSingleObject(process, o.interval) != WAIT_TIMEOUT) throw Error("process_exited_during_wait");
        }
    }
    return 0;
}
void emitMetrics() {
    if (!metrics.enabled) return;
    const auto field = [](const char* name, const TimedStat& stat) {
        return quote(name) + ":{\"calls\":" + std::to_string(stat.calls) + ",\"elapsed_ns\":" + std::to_string(stat.nanoseconds) + "}";
    };
    const std::string body = "{" + field("sha256", metrics.hash) + "," + field("VirtualQueryEx", metrics.query)
        + "," + field("ReadProcessMemory", metrics.rpm) + "," + field("process_identity_checks", metrics.alive)
        + "," + field("initial_identity_total", metrics.identity) + ",\"successful_read_bytes\":"
        + std::to_string(metrics.bytesRead) + ",\"timings_overlap\":true,\"runtime_semantics\":null}";
    if (binaryOutputMode) {
        BinWriter w;
        w.u64(qpcNowNs());
        w.str32(body);
        emitBinaryRawFrame(BinRsp::Metrics, 0, 0, w.buf.data(), w.buf.size(), true);
    } else {
        emit("native_metrics", body);
    }
}
}

int wmain(int argc, wchar_t** argv) {
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);
    try { const auto o = parse(argc, argv); const int result = o.fixture ? fixture() : collect(o); emitMetrics(); return result; }
    catch (const Error& e) {
        if (binaryOutputMode) {
            emitBinaryError(0, e, true, 0);
        } else {
            emit("native_error", "{\"reason\":" + quote(e.what()) + ",\"win32_error\":" + std::to_string(e.win32) + e.diagnosticField() + ",\"runtime_semantics\":null}");
        }
        emitMetrics();
        return 2;
    }
    catch (const std::exception& e) {
        if (binaryOutputMode) {
            Error wrapped(e.what());
            emitBinaryError(0, wrapped, true, 0);
        } else {
            emit("native_error", "{\"reason\":" + quote(e.what()) + ",\"runtime_semantics\":null}");
        }
        emitMetrics();
        return 3;
    }
}
