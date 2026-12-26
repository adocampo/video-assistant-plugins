// va_extract.cpp — carga el Widevine CDM de Chrome, genera un challenge
// (fuerza la carga de la clave privada RSA en memoria) y escanea la memoria
// del propio proceso buscando el material de clave.
//
// Uso: va_extract <libwidevinecdm.so> <chrome_binary> <pssh_file> <out_challenge> <modulus_file> <dumpdir>
//
// No persiste nada del CDM (allow_persistent_state=false, CreateFileIO=nullptr).

#include <dlfcn.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/mman.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <string>
#include <vector>

#include "content_decryption_module.h"
#include "content_decryption_module_ext.h"

using namespace cdm;

// ------------------------------------------------------------------ symbols
typedef void (*InitModuleFn)(const char*);
typedef void (*DeinitModuleFn)();
typedef const char* (*GetVersionFn)();
typedef bool (*VerifyHostFn)(const HostFile*, uint32_t);
typedef void* (*CreateInstanceFn)(int, const char*, uint32_t, GetCdmHostFunc, void*);

// ------------------------------------------------------------------ malloc interposition
// El ejecutable exporta malloc/free -> el CDM (dlopen) enlaza contra los nuestros.
// Al liberar bloques pequenos (tamano de clave) copiamos su contenido a un log.
#include <dlfcn.h>
static void* (*real_malloc)(size_t) = nullptr;
static void  (*real_free)(void*) = nullptr;
static void* (*real_realloc)(void*, size_t) = nullptr;
static void* (*real_calloc)(size_t, size_t) = nullptr;
static size_t (*real_usable)(void*) = nullptr;
static FILE* g_freelog = nullptr;
static int g_capture = 0;          // 0=no, 1=capturar
static thread_local int in_hook = 0;

static void init_hooks() {
    real_malloc  = (void*(*)(size_t))dlsym(RTLD_NEXT, "malloc");
    real_free    = (void(*)(void*))dlsym(RTLD_NEXT, "free");
    real_realloc = (void*(*)(void*, size_t))dlsym(RTLD_NEXT, "realloc");
    real_calloc  = (void*(*)(size_t, size_t))dlsym(RTLD_NEXT, "calloc");
    real_usable  = (size_t(*)(void*))dlsym(RTLD_NEXT, "malloc_usable_size");
}

extern "C" void* malloc(size_t s) {
    if (!real_malloc) init_hooks();
    return real_malloc(s);
}
extern "C" void free(void* p) {
    if (!real_free) init_hooks();
    if (p && g_capture && !in_hook && real_usable) {
        in_hook = 1;
        size_t sz = real_usable(p);
        if (sz >= 48 && sz <= 8192) {
            in_hook = 2; // evitar reentrancia del fwrite
            uint32_t h = 0; // header: tam
            h = (uint32_t)sz;
            fwrite(&h, 4, 1, g_freelog);
            fwrite(p, 1, sz, g_freelog);
        }
        in_hook = 0;
    }
    real_free(p);
}
extern "C" void* realloc(void* p, size_t s) {
    if (!real_realloc) init_hooks();
    return real_realloc(p, s);
}
extern "C" void* calloc(size_t a, size_t b) {
    if (!real_calloc) init_hooks();
    return real_calloc(a, b);
}

// ------------------------------------------------------------------ Buffer
class MyBuffer : public Buffer {
public:
    MyBuffer(uint32_t cap) : cap_(cap), size_(0) { data_ = (uint8_t*)malloc(cap); }
    ~MyBuffer() override { free(data_); }
    void Destroy() override { delete this; }
    uint32_t Capacity() const override { return cap_; }
    uint8_t* Data() override { return data_; }
    void SetSize(uint32_t size) override { size_ = size; }
    uint32_t Size() const override { return size_; }
private:
    uint8_t* data_;
    uint32_t cap_, size_;
};

// ------------------------------------------------------------------ Host
struct Timer { int64_t deadline_ms; void* ctx; };

class MyHost : public Host_10 {
public:
    Buffer* Allocate(uint32_t capacity) override { return new MyBuffer(capacity); }
    void SetTimer(int64_t delay_ms, void* context) override {
        struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts);
        timers.push_back({(int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000 + delay_ms, context});
    }
    Time GetCurrentWallTime() override {
        struct timespec ts; clock_gettime(CLOCK_REALTIME, &ts);
        return (double)ts.tv_sec + ts.tv_nsec / 1e9;
    }
    void OnInitialized(bool success) override { initialized = success; fprintf(stderr, "[host] OnInitialized(%d)\n", success); }
    void OnResolveKeyStatusPromise(uint32_t id, KeyStatus s) override { fprintf(stderr, "[host] OnResolveKeyStatusPromise(%u,%u)\n", id, s); }
    void OnResolveNewSessionPromise(uint32_t id, const char* sid, uint32_t n) override {
        fprintf(stderr, "[host] OnResolveNewSessionPromise(%u, '%.*s')\n", id, n, sid ? sid : "");
    }
    void OnResolvePromise(uint32_t id) override { fprintf(stderr, "[host] OnResolvePromise(%u)\n", id); }
    void OnRejectPromise(uint32_t id, Exception e, uint32_t sc, const char* msg, uint32_t n) override {
        fprintf(stderr, "[host] OnRejectPromise(%u, exc=%u, sc=%u, '%.*s')\n", id, e, sc, n, msg ? msg : "");
    }
    void OnSessionMessage(const char* sid, uint32_t sn, MessageType mt, const char* msg, uint32_t mn) override {
        fprintf(stderr, "[host] OnSessionMessage(type=%u, %u bytes)\n", mt, mn);
        got_message = true;
        if (out_path) {
            FILE* f = fopen(out_path, "wb");
            if (f) { fwrite(msg, 1, mn, f); fclose(f); }
        }
    }
    void OnSessionKeysChange(const char* sid, uint32_t sn, bool b, const KeyInformation* k, uint32_t n) override {
        fprintf(stderr, "[host] OnSessionKeysChange(%u keys)\n", n);
    }
    void OnExpirationChange(const char* sid, uint32_t sn, Time t) override {}
    void OnSessionClosed(const char* sid, uint32_t sn) override {}
    void SendPlatformChallenge(const char* s, uint32_t sn, const char* c, uint32_t cn) override {}
    void EnableOutputProtection(uint32_t m) override {}
    void QueryOutputProtectionStatus() override {}
    void OnDeferredInitializationDone(StreamType st, Status s) override {}
    FileIO* CreateFileIO(FileIOClient* c) override { fprintf(stderr, "[host] CreateFileIO -> nullptr\n"); return nullptr; }
    void RequestStorageId(uint32_t version) override { fprintf(stderr, "[host] RequestStorageId(%u)\n", version); }

    bool initialized = false, got_message = false;
    std::vector<Timer> timers;
    const char* out_path = nullptr;
};

static void* get_cdm_host(int version, void* user_data) {
    fprintf(stderr, "[shim] get_cdm_host(version=%d)\n", version);
    return user_data; // devolvemos el mismo host para 10/11
}

// ------------------------------------------------------------------ memscan
static void dump_window(const char* dir, const char* tag, long off, uint8_t* p, size_t avail_before, size_t len) {
    char path[512];
    snprintf(path, sizeof(path), "%s/%s_%lx.bin", dir, tag, off);
    FILE* f = fopen(path, "wb");
    if (!f) return;
    size_t before = avail_before < 1024 ? avail_before : 1024;
    fwrite(p - before, 1, before + len + 1024 < avail_before + len ? len + 1024 : len, f);
    fclose(f);
}

static void scan_mem(const uint8_t* pat, size_t patlen, const char* dumpdir, const char* tag) {
    FILE* maps = fopen("/proc/self/maps", "r");
    if (!maps) { fprintf(stderr, "[scan] no maps\n"); return; }
    int memfd = open("/proc/self/mem", O_RDONLY);
    char line[1024];
    int total_hits = 0;
    while (fgets(line, sizeof(line), maps)) {
        unsigned long lo, hi;
        char perms[8], path[512] = "";
        if (sscanf(line, "%lx-%lx %4s %*s %*s %*s %511[^\n]", &lo, &hi, perms, path) < 3) continue;
        if (perms[0] != 'r') continue;
        size_t len = hi - lo;
        if (len > 512UL * 1024 * 1024) continue; // saltar mapeos enormes
        std::vector<uint8_t> buf(len);
        ssize_t rd = pread(memfd, buf.data(), len, lo);
        if (rd <= 0) continue;
        for (ssize_t i = 0; i + (ssize_t)patlen <= rd; i++) {
            if (memcmp(buf.data() + i, pat, patlen) == 0) {
                fprintf(stderr, "[scan] %s HIT en %lx+%lx (%s)\n", tag, lo, (unsigned long)i, path);
                char fname[512];
                snprintf(fname, sizeof(fname), "%s/%s_%lx_%lx.bin", dumpdir, tag, lo, (unsigned long)i);
                FILE* f = fopen(fname, "wb");
                if (f) {
                    ssize_t from = i > 1024 ? i - 1024 : 0;
                    ssize_t to = i + (ssize_t)patlen + 2048 < rd ? i + (ssize_t)patlen + 2048 : rd;
                    fwrite(buf.data() + from, 1, to - from, f);
                    fclose(f);
                }
                total_hits++;
                if (total_hits > 40) { close(memfd); fclose(maps); return; }
            }
        }
    }
    fprintf(stderr, "[scan] %s: %d hits\n", tag, total_hits);
    close(memfd);
    fclose(maps);
}

static void dump_rw(const char* dumpdir, const char* tag) {
    char dir2[512];
    snprintf(dir2, sizeof(dir2), "%s/%s", dumpdir, tag);
    mkdir(dumpdir, 0755);
    mkdir(dir2, 0755);
    FILE* maps = fopen("/proc/self/maps", "r");
    if (!maps) return;
    int memfd = open("/proc/self/mem", O_RDONLY);
    char line[1024];
    int idx = 0;
    while (fgets(line, sizeof(line), maps)) {
        unsigned long lo, hi;
        char perms[8];
        if (sscanf(line, "%lx-%lx %4s", &lo, &hi, perms) < 3) continue;
        if (perms[0] != 'r' || perms[1] != 'w') continue;
        size_t len = hi - lo;
        if (len > 512UL * 1024 * 1024) continue;
        // buffer via mmap: NO toca el heap (si no, reutiliza el chunk de la clave y la pisa)
        void* mbuf = mmap(nullptr, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (mbuf == MAP_FAILED) continue;
        ssize_t rd = pread(memfd, mbuf, len, lo);
        if (rd > 0) {
            char path2[512];
            snprintf(path2, sizeof(path2), "%s/mem_%04d_%lx.bin", dir2, idx, lo);
            FILE* f = fopen(path2, "wb");
            if (f) { fwrite(mbuf, 1, rd, f); fclose(f); }
        }
        munmap(mbuf, len);
        idx++;
    }
    fprintf(stderr, "[shim] volcado %s: %d regiones rw\n", tag, idx);
    close(memfd);
    fclose(maps);
}

// ------------------------------------------------------------------ scanner concurrente
#include <thread>
#include <atomic>
static std::atomic<bool> g_scan_done{false};
static std::atomic<int> g_catches{0};
static std::vector<uint8_t> g_canary;      // limbs LE del modulus
static const char* g_catchdir = nullptr;

static void scanner_loop() {
    int memfd = open("/proc/self/mem", O_RDONLY);
    int passes = 0;
    while (!g_scan_done && g_catches < 6) {
        FILE* maps = fopen("/proc/self/maps", "r");
        if (!maps) break;
        char line[1024];
        while (fgets(line, sizeof(line), maps) && !g_scan_done) {
            unsigned long lo, hi;
            char perms[8];
            if (sscanf(line, "%lx-%lx %4s", &lo, &hi, perms) < 3) continue;
            if (perms[0] != 'r' || perms[1] != 'w') continue;
            size_t len = hi - lo;
            if (len > 512UL * 1024 * 1024) continue;
            void* mbuf = mmap(nullptr, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
            if (mbuf == MAP_FAILED) continue;
            ssize_t rd = pread(memfd, mbuf, len, lo);
            if (rd > (ssize_t)g_canary.size() && memmem(mbuf, rd, g_canary.data(), g_canary.size())) {
                int k = g_catches++;
                char path2[512];
                snprintf(path2, sizeof(path2), "%s/catch_%d_%lx.bin", g_catchdir, k, lo);
                FILE* f = fopen(path2, "wb");
                if (f) { fwrite(mbuf, 1, rd, f); fclose(f); }
                fprintf(stderr, "[scan] CANARY HIT en %lx+%ld -> %s\n", lo, (long)(lo*0), path2);
            }
            munmap(mbuf, len);
        }
        fclose(maps);
        passes++;
    }
    fprintf(stderr, "[scan] scanner terminado tras %d pasadas, %d catches\n", passes, g_catches.load());
    close(memfd);
}

// ------------------------------------------------------------------ main
int main(int argc, char** argv) {
    if (argc < 7) {
        fprintf(stderr, "uso: %s <libwidevinecdm.so> <chrome_binary> <pssh_file> <out_challenge> <modulus_file> <dumpdir>\n", argv[0]);
        return 2;
    }
    const char* lib_path = argv[1];
    const char* chrome_path = argv[2];
    const char* pssh_file = argv[3];
    const char* out_challenge = argv[4];
    const char* modulus_file = argv[5];
    const char* dumpdir = argv[6];
    mkdir(dumpdir, 0755);

    // PSSH
    std::vector<uint8_t> pssh;
    { FILE* f = fopen(pssh_file, "rb"); if (!f) { perror("pssh"); return 2; }
      uint8_t b; while (fread(&b, 1, 1, f)) pssh.push_back(b); fclose(f); }
    // modulus (128 bytes BE)
    std::vector<uint8_t> n(128);
    { FILE* f = fopen(modulus_file, "rb"); if (!f) { perror("modulus"); return 2; }
      if (fread(n.data(), 1, 128, f) != 128) { fprintf(stderr, "modulus debe ser 128 bytes\n"); return 2; } fclose(f); }

    void* hdl = dlopen(lib_path, RTLD_LAZY);
    if (!hdl) { fprintf(stderr, "dlopen: %s\n", dlerror()); return 1; }
    auto init_mod = (InitModuleFn)dlsym(hdl, "InitializeCdmModule_4");
    auto deinit_mod = (DeinitModuleFn)dlsym(hdl, "DeinitializeCdmModule");
    auto get_ver = (GetVersionFn)dlsym(hdl, "GetCdmVersion");
    auto verify_host = (VerifyHostFn)dlsym(hdl, "VerifyCdmHost_0");
    auto create_inst = (CreateInstanceFn)dlsym(hdl, "CreateCdmInstance");
    if (!init_mod || !get_ver || !verify_host || !create_inst) {
        fprintf(stderr, "dlsym fallo: %s\n", dlerror()); return 1;
    }
    fprintf(stderr, "[shim] CDM version: %s\n", get_ver());

    // resource path = directorio del CDM
    std::string res(lib_path);
    size_t slash = res.rfind('/');
    if (slash != std::string::npos) {
        slash = res.rfind('/', slash - 1); // subir de _platform_specific/...
        if (slash != std::string::npos) res = res.substr(0, slash);
    }
    fprintf(stderr, "[shim] InitializeCdmModule_4('%s')\n", res.c_str());
    init_mod(res.c_str());

    int cfd = open(chrome_path, O_RDONLY);
    if (cfd < 0) { perror("chrome"); return 1; }
    HostFile hf(chrome_path, cfd, kInvalidPlatformFile);
    bool ok = verify_host(&hf, 1);
    fprintf(stderr, "[shim] VerifyCdmHost_0 -> %d\n", ok);
    close(cfd);
    if (!ok) fprintf(stderr, "[shim] WARNING: verificacion fallo, continuando\n");

    MyHost host;
    host.out_path = out_challenge;
    const char* ks = "com.widevine.alpha";

    // captura de frees durante init (por si la clave se descifra ahi)
    char fl_init[512], fl_sign[512];
    snprintf(fl_init, sizeof(fl_init), "%s/freelog_init.bin", dumpdir);
    snprintf(fl_sign, sizeof(fl_sign), "%s/freelog_sign.bin", dumpdir);
    g_freelog = fopen(fl_init, "wb"); g_capture = g_freelog ? 1 : 0;

    auto cdm = (ContentDecryptionModule_10*)create_inst(10, ks, strlen(ks), get_cdm_host, &host);
    if (!cdm) { fprintf(stderr, "[shim] CreateCdmInstance fallo\n"); return 1; }
    fprintf(stderr, "[shim] CDM instance: %p\n", (void*)cdm);

    cdm->Initialize(false, false, false);
    if (!host.initialized) { fprintf(stderr, "[shim] no inicializado\n"); return 1; }
    g_capture = 0; if (g_freelog) { fclose(g_freelog); g_freelog = nullptr; }
    fprintf(stderr, "[shim] freelog_init cerrado\n");

    g_freelog = fopen(fl_sign, "wb"); g_capture = g_freelog ? 1 : 0;
    cdm->CreateSessionAndGenerateRequest(1, kTemporary, kCenc, pssh.data(), pssh.size());

    // event loop: timers hasta 8s o mensaje recibido
    struct timespec ts0, ts;
    clock_gettime(CLOCK_MONOTONIC, &ts0);
    while (!host.got_message) {
        clock_gettime(CLOCK_MONOTONIC, &ts);
        int64_t now = (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
        if (ts.tv_sec - ts0.tv_sec > 8) break;
        for (auto& t : host.timers) {
            if (t.deadline_ms <= now) { t.deadline_ms = INT64_MAX; cdm->TimerExpired(t.ctx); }
        }
        usleep(2000);
    }
    fprintf(stderr, "[shim] challenge: %s\n", host.got_message ? "OK" : "NO");

    // volcado A: estado justo tras el challenge, ANTES de tocar el heap nosotros
    dump_rw(dumpdir, "memA");

    // --- escaneo de memoria ---
    // patron 1: DER privada PKCS#1 -> "02 81 81 00 <n> 02 03 01 00 01"
    {
        std::vector<uint8_t> pat = {0x02, 0x81, 0x81, 0x00};
        pat.insert(pat.end(), n.begin(), n.end());
        std::vector<uint8_t> pat2 = pat;
        uint8_t tail[] = {0x02, 0x03, 0x01, 0x00, 0x01};
        pat.insert(pat.end(), tail, tail + 5);
        scan_mem(pat.data(), pat.size(), dumpdir, "der_priv");
        scan_mem(pat2.data(), pat2.size(), dumpdir, "der_n");
    }
    // patron 2: limbs little-endian
    {
        std::vector<uint8_t> rev(n.rbegin(), n.rend());
        scan_mem(rev.data(), rev.size(), dumpdir, "le_n");
    }
    // patron 3: SPKI publica en memoria
    {
        std::vector<uint8_t> pat = {0x30, 0x81, 0x89, 0x02, 0x81, 0x81, 0x00};
        pat.insert(pat.end(), n.begin(), n.end());
        scan_mem(pat.data(), pat.size(), dumpdir, "spki");
    }

    // scanner concurrente: caza la clave durante las firmas
    g_canary.assign(n.rbegin(), n.rend());
    g_catchdir = dumpdir;
    std::thread scanner(scanner_loop);

    // firma muchas veces mas (mantiene la clave privada viva en memoria)
    for (int i = 0; i < 2000; i++) {
        cdm->CreateSessionAndGenerateRequest(100 + i, kTemporary, kCenc, pssh.data(), pssh.size());
        struct timespec t2; clock_gettime(CLOCK_MONOTONIC, &t2);
        int64_t now = (int64_t)t2.tv_sec * 1000 + t2.tv_nsec / 1000000;
        for (auto& t : host.timers)
            if (t.deadline_ms <= now) { t.deadline_ms = INT64_MAX; cdm->TimerExpired(t.ctx); }
    }
    fprintf(stderr, "[shim] 2000 firmas extra hechas\n");
    g_scan_done = true;
    scanner.join();
    g_capture = 0;
    if (g_freelog) { fflush(g_freelog); fclose(g_freelog); g_freelog = nullptr; }

    dump_rw(dumpdir, "memB");

    if (deinit_mod) deinit_mod();
    dlclose(hdl);
    return host.got_message ? 0 : 1;
}
