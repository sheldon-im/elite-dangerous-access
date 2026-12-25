#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <tlhelp32.h>
#include <bcrypt.h>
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
              << ",\"observed_at\":" << quote(now()) << ",\"payload\":" << payload << "}\n";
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
    emitBuf += "\",\"payload\":";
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
    return a.dwVolumeSerialNumber == b.dwVolumeSerialNumber && a.nFileIndexHigh == b.nFileIndexHigh && a.nFileIndexLow == b.nFileIndexLow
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
        if (active && elapsed() >= maximumMilliseconds) throw Error("packet_time_limit_exceeded");
    }
    DWORD waitMilliseconds() const {
        const auto milliseconds = elapsed();
        if (milliseconds >= maximumMilliseconds) throw Error("packet_time_limit_exceeded");
        return static_cast<DWORD>(maximumMilliseconds - milliseconds);
    }
    void begin(uint64_t commandId, uint64_t count, uint64_t milliseconds, bool fast = false) {
        if (active) throw Error("packet_nested_begin");
        if (!count || count > 12000 || !milliseconds || milliseconds > 300000) throw Error("packet_limits_invalid");
        id = commandId; maximumCommands = count; maximumMilliseconds = milliseconds; fastMode = fast;
        commands = firstCommand = lastCommand = 0; mapping.clear(); initialRanges.clear(); anchors.clear();
        recordedPageIndex.clear(); lastInitialRange = {}; hasLastInitialRange = false;
        if (!fast) { mapping.reserve(256); recordedPageIndex.reserve(256); }
        anchors.reserve(256);
        pendingStr = ",\"packet_id\":" + std::to_string(id) + ",\"pending\":true,\"validated\":false,\"product_eligible\":false,\"aba_excluded\":false";
        started = std::chrono::steady_clock::now(); active = true;
    }
    void reset() {
        active = false;
        fastMode = false;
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
    uint64_t validate(HANDLE process, const std::function<void()>& identity) const {
        checkTime(); identity();
        for (const auto& anchor : anchors) {
            uint64_t actual = 0;
            readInto(process, anchor.first, &actual, sizeof(actual), identity);
            if (actual != anchor.second) throw Error::changedAnchor(anchor.first, anchor.second, actual);
            checkTime();
        }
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
// on that event, target exit, or the exact packet deadline. At most two 4096-byte
// chunks can be queued. No polling sleep and no thread in the target process.
class ServerInput {
    struct Chunk { std::string bytes; uint64_t newlines = 0; DWORD error = 0; bool eof = false; };
    struct ReaderState {
        HANDLE input = GetStdHandle(STD_INPUT_HANDLE);
        Handle ready{CreateEventW(nullptr, TRUE, FALSE, nullptr)};
        Handle stopping{CreateEventW(nullptr, TRUE, FALSE, nullptr)};
        Handle room{CreateSemaphoreW(nullptr, 4, 4, nullptr)};
        std::mutex mutex;
        std::deque<Chunk> queue;
        std::atomic<uint64_t> queuedNewlines{0};
        ReaderState() {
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
            const DWORD waitMs = !packet ? INFINITE : (packet->fastMode ? 200u : packet->waitMilliseconds());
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
struct Options {
    DWORD pid = 0;
    std::wstring path;
    std::string sha;
    uint64_t creation = 0, rva = 0, address = 0, ownerSlot = 0, owner = 0, span = 65536;
    size_t size = 64;
    unsigned samples = 1, interval = 0;
    bool hasRva = false, hasAddress = false, fixture = false, serve = false;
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
    for (const DWORD kind : {PAGE_WRITECOMBINE, PAGE_NOCACHE}) {
        auto graphics = VirtualAlloc(nullptr, 4096, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE | kind);
        require(graphics != nullptr, "fixture_alloc_failed");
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
    std::thread churn;
    auto stopChurn = [&]() { churning = false; if (churn.joinable()) churn.join(); };
    emit("fixture_ready", "{\"pid\":" + std::to_string(GetCurrentProcessId()) + ",\"creation_filetime\":" + quote(std::to_string(creationTime(GetCurrentProcess()))) + ",\"address\":" + quote(hex(reinterpret_cast<uint64_t>(allocation))) + ",\"owner_address\":" + quote(hex(reinterpret_cast<uint64_t>(&ownerSlot))) + ",\"heap_owner_address\":" + quote(hex(reinterpret_cast<uint64_t>(allocation) + 64)) + ",\"guard_address\":" + quote(hex(reinterpret_cast<uint64_t>(allocation) + 4096)) + ",\"wide_address\":" + quote(hex(wideAddress)) + ",\"wide_high_address\":" + quote(hex(wideHigh)) + ",\"vtable_rva\":" + quote(hex(table - reinterpret_cast<uint64_t>(GetModuleHandleW(nullptr)))) + "}");
    std::string command;
    while (std::getline(std::cin, command)) {
        if (command == "exit") break;
        if (command == "churn") {
            stopChurn(); churning = true;
            churn = std::thread([&]() {
                auto counter = reinterpret_cast<volatile LONG64*>(static_cast<char*>(allocation) + 264);
                while (churning.load(std::memory_order_relaxed)) {
                    InterlockedIncrement64(counter);
                    InterlockedIncrement64(&fixtureModuleCounter);
                }
            });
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
        if (command == "invalidate-vtables") { memset(static_cast<char*>(allocation) + 256, 0, 8); memset(static_cast<char*>(allocation) + 512, 0, 8); emit("fixture_vtables_invalidated", "{}"); }
        if (command == "release") { stopChurn(); ownerSlot = 0; VirtualFree(allocation, 0, MEM_RELEASE); allocation = nullptr; emit("fixture_released", "{}"); }
    }
    stopChurn();
    if (fixtureVtableProtectionChanged) {
        const auto pageSize = systemPageSize();
        require(VirtualProtect(reinterpret_cast<void*>(table - table % pageSize), static_cast<size_t>(pageSize),
                               fixtureVtableProtection, &oldProtection) != 0, "fixture_restore_failed");
    }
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
void objectSnapshot(HANDLE process, const ObjectRequest& req, uint64_t base, uint64_t imageSize, const std::function<void()>& alive, uint64_t commandId = 0, PacketScope* packet = nullptr, bool flush = true, const ObjectScratch* scratch = nullptr) {
    if (req.expectedVtable >= imageSize || imageSize - req.expectedVtable < 8) throw Error("object_vtable_rva_outside_image");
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
    size_t maxFieldSize = 0;
    size_t totalFieldBytes = 0;
    for (size_t i = 0; i < req.fieldCount; ++i) {
        maxFieldSize = std::max(maxFieldSize, req.fields[i].second);
        totalFieldBytes += req.fields[i].second;
    }
    std::vector<unsigned char> localFirst, localSecond;
    unsigned char* firstPtr = nullptr;
    unsigned char* secondPtr = nullptr;
    if (scratch && scratch->firstRead && scratch->secondRead
        && scratch->firstRead->size() >= maxFieldSize && scratch->secondRead->size() >= maxFieldSize) {
        firstPtr = scratch->firstRead->data();
        secondPtr = scratch->secondRead->data();
    } else {
        localFirst.resize(maxFieldSize);
        localSecond.resize(maxFieldSize);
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
    for (unsigned sample = 0; sample < req.samples; ++sample) {
        if (!packet) revalidateRegions(process, originalMapping, "object_before_sample");
        checkObject();
        auto mapping = originalMapping;
        payload.clear();
        payload.reserve(totalFieldBytes * 4 + req.fieldCount * 128 + 512);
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
        appendNowIso(payload);
        payload += "\",\"object_address\":\"";
        appendHexU64(payload, req.objectAddress);
        payload += "\",\"vtable_rva\":\"";
        appendHexU64(payload, req.expectedVtable);
        payload += "\",\"vtable_checked_per_field\":true,\"mapping_validation\":\"";
        payload += (packet ? packet->pendingMappingValidation() : "batch_start_and_end");
        payload += "\",\"fields\":[";
        for (size_t index = 0; index < req.fieldCount; ++index) {
            if (index) payload += ',';
            const auto& field = req.fields[index];
            payload += "{\"offset\":\"";
            appendHexU64(payload, field.first);
            payload += "\",\"size\":";
            payload += std::to_string(field.second);
            try {
                const uint64_t address = req.objectAddress + field.first;
                const size_t fieldSize = field.second;
                if (packet) packet->ensure(process, address, fieldSize, "object_field");
                else if (!covered(mapping, address, fieldSize)) {
                    const auto extra = regions(process, address, fieldSize);
                    for (const auto& region : extra)
                        if (std::find(mapping.begin(), mapping.end(), region) == mapping.end()) mapping.push_back(region);
                }
                readInto(process, address, firstPtr, fieldSize);
                checkObject();
                readInto(process, address, secondPtr, fieldSize);
                const bool equal = std::memcmp(firstPtr, secondPtr, fieldSize) == 0;
                // The existing rejection occurs before the final vtable check.
                if (packet && !equal) {
                    std::vector<unsigned char> firstVec(firstPtr, firstPtr + fieldSize);
                    std::vector<unsigned char> secondVec(secondPtr, secondPtr + fieldSize);
                    throw differentReads("object_field", address, firstVec, secondVec, false);
                }
                const size_t hexLen = fieldSize * 2;
                payload.reserve(payload.size() + hexLen * 2 + 64);
                payload += ",\"first_hex\":\"";
                const size_t hexStart = payload.size();
                appendBytesHex(payload, firstPtr, fieldSize);
                payload += "\",\"second_hex\":\"";
                if (equal) {
                    const size_t dstStart = payload.size();
                    payload.resize(dstStart + hexLen);
                    std::memcpy(payload.data() + dstStart, payload.data() + hexStart, hexLen);
                } else {
                    appendBytesHex(payload, secondPtr, fieldSize);
                }
                payload += "\",\"stable\":";
                payload += (equal ? "true" : "false");
                payload += ",\"error\":null";
            } catch (const Error& error) {
                if (packet) throw;
                payload += ",\"stable\":false,\"error\":";
                payload += quote(error.what());
                payload += ",\"win32_error\":";
                payload += std::to_string(error.win32);
            }
            checkObject();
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
    const uint64_t began = GetTickCount64();
    uint64_t attempted = 0, readBytes = 0, queried = 0, errors = 0, skipped = 0;
    unsigned hits = 0;
    std::string stop = "range_exhausted";
    auto limit = [&]() {
        if (attempted >= o.scanBudget) { stop = "byte_budget"; return true; }
        if (GetTickCount64() - began >= o.scanMilliseconds) { stop = "time_budget"; return true; }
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
    emit("native_scan_summary", "{\"pid\":" + std::to_string(o.pid) + ",\"build_id\":" + quote(o.sha) + ",\"stop_reason\":" + quote(stop) + ",\"next_address\":" + quote(hex(cursor)) + ",\"requested_end\":" + quote(hex(end)) + ",\"bytes_attempted\":" + std::to_string(attempted) + ",\"bytes_read\":" + std::to_string(readBytes) + ",\"snapshot_read_bytes\":" + std::to_string(static_cast<uint64_t>(hits) * o.scanSnapshot * 2) + ",\"queried_regions\":" + std::to_string(queried) + ",\"skipped_regions\":" + std::to_string(skipped) + ",\"read_errors\":" + std::to_string(errors) + ",\"hits\":" + std::to_string(hits) + ",\"elapsed_ms\":" + std::to_string(GetTickCount64() - began) + ",\"alignment\":8,\"memory_type\":\"MEM_PRIVATE\",\"search_complete\":" + (cursor >= end && errors == 0 ? "true" : "false") + ",\"runtime_semantics\":null}");
}
int serveReads(HANDLE process, const Options& o, HANDLE imageFile, const BY_HANDLE_FILE_INFORMATION& identity, uint64_t base, uint64_t imageSize, const std::function<void()>& alive) {
    emit("native_server_ready", "{\"protocol\":\"read address size ownerSlot expectedOwner span; read_batch addr:size:slot:owner:span ... (packet only); object address vtableRva offset:size [offset:size ...]; module rva size (packet only); module_batch rva:size ... (packet only); scan_vtable vtableRva [maxHits] [maxMs] [startAddress]; begin maxCommands maxElapsedMs; begin_fast maxCommands maxElapsedMs; end packetId; end_retry packetId; discard packetId; quit\",\"max_read_size\":65536,\"max_owner_span\":67108864,\"max_object_fields\":64,\"packet_protocol\":1,\"packet_fast_mode\":true,\"packet_end_retry\":true,\"packet_discard\":true,\"module_packet_reads\":true,\"read_batch_protocol\":1,\"max_batch_reads\":64,\"max_batch_bytes\":262144,\"max_packet_commands\":12000,\"max_packet_elapsed_ms\":300000,\"packet_requires_pipe\":true,\"identity_pinned\":true,\"vtable_scan_protocol\":1,\"vtable_scan_resume\":true,\"runtime_semantics\":null}");
    uint64_t commandId = 0;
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
            commandId = nextCommand;
            commandReceived = true;
            if (!packet.active) {
                checkedIdentity();
            } else {
                alive();
            }
            std::string_view rest(line);
            std::string_view verb, extra;
            std::array<std::string_view, 5> arguments;
            if (!nextAsciiToken(rest, verb)) {
                if (packet.active) packet.checkTime();
                throw Error("unknown_server_command");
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
                uint64_t endQueries;
                try {
                    endQueries = packet.validate(process, checkedIdentity);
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
                packet.active = false;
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
                const uint64_t began = GetTickCount64();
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
                    if (GetTickCount64() - began >= maxMs) { timeLimit = true; break; }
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
                        if (GetTickCount64() - began >= maxMs) { timeLimit = true; break; }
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
                const uint64_t elapsedMs = GetTickCount64() - began;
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
                readInto(process, address, firstBuf, readSize, alive);
                packet.checkTime();
                readInto(process, address, secondBuf, readSize, alive);
                packet.checkTime();
                if (std::memcmp(firstBuf, secondBuf, readSize) != 0) {
                    std::vector<unsigned char> firstVec(firstBuf, firstBuf + readSize);
                    std::vector<unsigned char> secondVec(secondBuf, secondBuf + readSize);
                    throw differentReads("module", address, firstVec, secondVec);
                }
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
                payloadBuf += ",\"bytes_hex\":\"";
                appendBytesHex(payloadBuf, firstBuf, readSize);
                payloadBuf += "\",\"double_read_equal\":true,\"owner_anchor_checked\":false,\"main_image_mapping_verified\":true,\"mapping_validation\":\"";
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
                for (size_t idx = 0; idx < reqCount; ++idx) {
                    const uint64_t address = base + reqs[idx].rva;
                    const size_t readSize = reqs[idx].size;
                    packet.ensure(process, address, readSize, "module");
                    packet.checkRecordedPages(address, readSize,
                        [base](const Region& region) { return region.type == MEM_IMAGE && region.allocation == base; },
                        "rva_mapping_not_main_image");
                    readInto(process, address, firstBuf, readSize, alive);
                    readInto(process, address, secondBuf, readSize, alive);
                    if (std::memcmp(firstBuf, secondBuf, readSize) != 0) {
                        std::vector<unsigned char> firstVec(firstBuf, firstBuf + readSize);
                        std::vector<unsigned char> secondVec(secondBuf, secondBuf + readSize);
                        throw differentReads("module", address, firstVec, secondVec);
                    }
                    if (idx) payloadBuf += ',';
                    payloadBuf += '"';
                    appendBytesHex(payloadBuf, firstBuf, readSize);
                    payloadBuf += '"';
                }
                packet.checkTime();
                payloadBuf += "],\"double_read_equal\":true,\"owner_anchor_checked\":false,\"main_image_mapping_verified\":true,\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
                payloadBuf += packet.pending();
                payloadBuf += '}';
                emitFast("native_pending_module_batch_sample", payloadBuf, !input.hasPendingLine());
                continue;
            }
            if (verb == "read_batch") {
                if (!packet.active) throw Error("read_batch_requires_active_packet");
                struct ReadReq { uint64_t address, slot, owner, span; size_t size; };
                std::array<ReadReq, 64> reqs{};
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
                    totalBytes += static_cast<size_t>(sz);
                    if (totalBytes > kMaxBatchBytes) throw Error("batch_bytes_exceeds_262144");
                    reqs[reqCount++] = {address, slot, owner, span, static_cast<size_t>(sz)};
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
                bool hasLastOwner = false;
                uint64_t lastVerifiedSlot = 0;
                uint64_t lastVerifiedOwner = 0;
                for (size_t idx = 0; idx < reqCount; ++idx) {
                    const auto& rq = reqs[idx];
                    packet.anchor(process, rq.slot, rq.owner);
                    packet.ensure(process, rq.address, rq.size, "data");
                    uint64_t currentOwner = 0;
                    const bool skipLeading = packet.fastMode && hasLastOwner
                        && rq.slot == lastVerifiedSlot && rq.owner == lastVerifiedOwner;
                    hasLastOwner = false;
                    if (!skipLeading) {
                        readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                        if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                    }
                    readInto(process, rq.address, firstBuf, rq.size, alive);
                    readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                    if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                    readInto(process, rq.address, secondBuf, rq.size, alive);
                    readInto(process, rq.slot, &currentOwner, sizeof(currentOwner), alive);
                    if (currentOwner != rq.owner) throw Error("owner_anchor_mismatch");
                    if (std::memcmp(firstBuf, secondBuf, rq.size) != 0) {
                        std::vector<unsigned char> firstVec(firstBuf, firstBuf + rq.size);
                        std::vector<unsigned char> secondVec(secondBuf, secondBuf + rq.size);
                        throw differentReads("data", rq.address, firstVec, secondVec);
                    }
                    if (packet.fastMode) {
                        lastVerifiedSlot = rq.slot;
                        lastVerifiedOwner = rq.owner;
                        hasLastOwner = true;
                    }
                    if (idx) payloadBuf += ',';
                    payloadBuf += '"';
                    appendBytesHex(payloadBuf, firstBuf, rq.size);
                    payloadBuf += '"';
                }
                packet.checkTime();
                payloadBuf += "],\"double_read_equal\":true,\"owner_anchor_checked\":true,\"object_lifetime\":\"unproven\",\"runtime_semantics\":null";
                payloadBuf += packet.pending();
                payloadBuf += ",\"mapping_validation\":\"";
                payloadBuf += packet.pendingMappingValidation();
                payloadBuf += "\",\"atomic_snapshot\":false}";
                emitFast("native_pending_batch_sample", payloadBuf, !input.hasPendingLine());
                continue;
            }
            if (verb != "read") throw Error("unknown_server_command");
            for (auto& argument : arguments) if (!nextAsciiToken(rest, argument)) throw Error("read_requires_five_arguments");
            if (nextAsciiToken(rest, extra)) throw Error("unexpected_server_argument");
            std::array<uint64_t, 5> values{};
            for (size_t index = 0; index < arguments.size(); ++index) values[index] = parseU64Ascii(arguments[index]);
            const uint64_t address = values[0], size = values[1], slot = values[2], owner = values[3], span = values[4];
            if (!size || size > kMaxReadSize) throw Error("read_size_must_be_1_to_65536");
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
            checkOwner();
            readInto(process, address, firstBuf, readSize, alive);
            checkOwner();
            readInto(process, address, secondBuf, readSize, alive);
            checkOwner();
            if (!packet.active) {
                alive();
                revalidateRegions(process, mapping, "served_after_sample");
            }
            if (std::memcmp(firstBuf, secondBuf, readSize) != 0) {
                std::vector<unsigned char> firstVec(firstBuf, firstBuf + readSize);
                std::vector<unsigned char> secondVec(secondBuf, secondBuf + readSize);
                throw differentReads("data", address, firstVec, secondVec);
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
            payloadBuf += ",\"bytes_hex\":\"";
            appendBytesHex(payloadBuf, firstBuf, readSize);
            payloadBuf += "\",\"double_read_equal\":true,\"owner_address\":\"";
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
                && (reason == "owner_anchor_mismatch"
                    || reason == "object_vtable_mismatch"
                    || reason == "unstable_double_read"
                    || reason == "packet_anchor_changed"
                    || reason == "read_failed_or_partial"
                    || (commandReceived && reason == "packet_time_limit_exceeded"));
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
    emit("native_server_stopped", "{\"commands\":" + std::to_string(commandId) + ",\"runtime_semantics\":null}");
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
    Handle expected(CreateFileW(o.path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, FILE_FLAG_SEQUENTIAL_SCAN, nullptr));
    require(expected.value != INVALID_HANDLE_VALUE, "expected_image_open_failed");
    Handle actual(CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr));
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
    Handle moduleFile(CreateFileW(entry.szExePath, GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr));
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
    emit("native_metrics", "{" + field("sha256", metrics.hash) + "," + field("VirtualQueryEx", metrics.query) + "," + field("ReadProcessMemory", metrics.rpm) + "," + field("process_identity_checks", metrics.alive) + "," + field("initial_identity_total", metrics.identity) + ",\"successful_read_bytes\":" + std::to_string(metrics.bytesRead) + ",\"timings_overlap\":true,\"runtime_semantics\":null}");
}
}

int wmain(int argc, wchar_t** argv) {
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);
    SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);
    try { const auto o = parse(argc, argv); const int result = o.fixture ? fixture() : collect(o); emitMetrics(); return result; }
    catch (const Error& e) { emit("native_error", "{\"reason\":" + quote(e.what()) + ",\"win32_error\":" + std::to_string(e.win32) + e.diagnosticField() + ",\"runtime_semantics\":null}"); emitMetrics(); return 2; }
    catch (const std::exception& e) { emit("native_error", "{\"reason\":" + quote(e.what()) + ",\"runtime_semantics\":null}"); emitMetrics(); return 3; }
}
