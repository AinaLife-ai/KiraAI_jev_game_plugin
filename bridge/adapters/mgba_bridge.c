/* KiraAI mGBA helper: GBA emulator (headless or SDL2 window) + line protocol.
 * Links against libmgba (Alpine: apk add libmgba-dev) and optionally SDL2
 * (apk add sdl2-dev; compile with -DHAVE_SDL2) for a visible window.
 *
 * Protocol (newline, ASCII):
 *   PING                       -> {"ok":true}
 *   INFO                       -> {"ok":true,"frames":N,"width":240,"height":160,
 *                                  "sdl":bool,"window":bool,"scale":N}
 *   READ <hexaddr> <len>       -> {"ok":true,"hex":"..."}
 *   RUN <frames>               -> {"ok":true,"frames":N}
 *   KEY <name> <frames>        -> {"ok":true}   (names: A B Select Start Right Left Up Down R L wait)
 *   FRAME                      -> {"ok":true,"frame":N,"width":W,"height":H,"rgb":"<base64>"}
 *   SCREENSHOT <path>          -> {"ok":true}   (writes binary PPM P6)
 *   DIALOG_OPEN                -> {"ok":true,"open":bool}
 *   MENU_OPEN                  -> {"ok":true,"open":bool}  (start menu, pixel probe)
 *   SAVE_STATE <slot>          -> {"ok":true}
 *   LOAD_STATE <slot>          -> {"ok":true}
 *   RESET                      -> {"ok":true}
 *   FLUSH_SAVE                 -> {"ok":true}
 *   QUIT                       -> {"ok":true} then exit
 *
 * CLI: --rom FILE --port PORT [--save FILE.sav] [--state-dir DIR]
 *      [--window] [--scale N]
 *
 * With --window the emulator opens an SDL2 window (keyboard: Z=A, X=B,
 * Enter=Start, Backspace=Select, arrows=D-pad, A=L, S=R). If SDL2 support
 * was not compiled in or no display is available it falls back to headless
 * and reports "window":false in INFO.
 */
#define _DEFAULT_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <time.h>
#include <unistd.h>

#include <mgba/core/core.h>
#include <mgba/core/config.h>
#include <mgba/core/serialize.h>
#include <mgba/core/interface.h>
#include <mgba-util/vfs.h>

#ifdef HAVE_SDL2
#include <SDL.h>
#endif

static struct mCore* gCore = NULL;
static color_t* gVideo = NULL;
static unsigned gWidth = 240, gHeight = 160;
static pthread_mutex_t gMutex = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t gKeyMutex = PTHREAD_MUTEX_INITIALIZER;
static volatile int gRunning = 1;
static volatile uint32_t gKeys = 0;      /* socket-driven keys */
static volatile uint32_t gKeysWin = 0;   /* SDL keyboard keys */
static int gListen = -1;
static char gSavePath[1024];
static char gStateDir[1024];
static int gWindowRequested = 0;
static int gScale = 2;
static int gSdlReady = 0;

#ifdef HAVE_SDL2
static SDL_Window* gWin = NULL;
static SDL_Renderer* gRen = NULL;
static SDL_Texture* gTex = NULL;
#endif

static void shutdownListen(void) {
    if (gListen >= 0) {
        shutdown(gListen, SHUT_RDWR);
        close(gListen);
        gListen = -1;
    }
}

static void onSignal(int sig) {
    (void)sig;
    gRunning = 0;
    shutdownListen();
}

static uint32_t keyBit(const char* name) {
    if (!strcasecmp(name, "A")) return 1u << 0;
    if (!strcasecmp(name, "B")) return 1u << 1;
    if (!strcasecmp(name, "SELECT")) return 1u << 2;
    if (!strcasecmp(name, "START")) return 1u << 3;
    if (!strcasecmp(name, "RIGHT")) return 1u << 4;
    if (!strcasecmp(name, "LEFT")) return 1u << 5;
    if (!strcasecmp(name, "UP")) return 1u << 6;
    if (!strcasecmp(name, "DOWN")) return 1u << 7;
    if (!strcasecmp(name, "R")) return 1u << 8;
    if (!strcasecmp(name, "L")) return 1u << 9;
    return 0;
}

static void sleepMs(double ms) {
    struct timespec ts;
    ts.tv_sec = (time_t)(ms / 1000.0);
    ts.tv_nsec = (long)((ms - ts.tv_sec * 1000.0) * 1000000.0);
    nanosleep(&ts, NULL);
}

static void* emuThread(void* arg) {
    (void)arg;
    const double period = 1000.0 / 59.7275;
    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);
    while (gRunning) {
        pthread_mutex_lock(&gMutex);
        if (gCore) {
            gCore->setKeys(gCore, (uint32_t)(gKeys | gKeysWin));
            gCore->runFrame(gCore);
        }
        pthread_mutex_unlock(&gMutex);
        next.tv_nsec += (long)(period * 1000000.0);
        if (next.tv_nsec >= 1000000000L) {
            next.tv_sec += 1;
            next.tv_nsec -= 1000000000L;
        }
        struct timespec now;
        clock_gettime(CLOCK_MONOTONIC, &now);
        double diff = (next.tv_sec - now.tv_sec) * 1000.0 +
                      (next.tv_nsec - now.tv_nsec) / 1000000.0;
        if (diff > 1.0) sleepMs(diff);
        else if (diff < -50.0) {
            clock_gettime(CLOCK_MONOTONIC, &next);
        }
    }
    return NULL;
}

static void flushSave(void) {
    if (!gCore || !gSavePath[0]) return;
    void* sram = NULL;
    size_t size = gCore->savedataClone(gCore, &sram);
    if (!size || !sram) return;
    FILE* f = fopen(gSavePath, "wb");
    if (f) {
        fwrite(sram, 1, size, f);
        fclose(f);
    }
    free(sram);
}

static bool writePpm(const char* path) {
    if (!gVideo || !path || !*path) return false;
    FILE* f = fopen(path, "wb");
    if (!f) return false;
    fprintf(f, "P6\n%u %u\n255\n", gWidth, gHeight);
    unsigned char* out = malloc((size_t)gWidth * gHeight * 3);
    if (!out) {
        fclose(f);
        return false;
    }
    for (unsigned i = 0; i < gWidth * gHeight; i++) {
        uint32_t c = (uint32_t)gVideo[i];
        out[i * 3 + 0] = (unsigned char)(c & 0xFF);
        out[i * 3 + 1] = (unsigned char)((c >> 8) & 0xFF);
        out[i * 3 + 2] = (unsigned char)((c >> 16) & 0xFF);
    }
    fwrite(out, 1, (size_t)gWidth * gHeight * 3, f);
    free(out);
    fclose(f);
    return true;
}

static bool statePath(int slot, bool write, char* out, size_t outsz) {
    if (!gStateDir[0]) return false;
    mkdir(gStateDir, 0755);
    snprintf(out, outsz, "%s/state_%d.ss1", gStateDir, slot);
    return true;
}

static void hexEncode(const uint8_t* data, size_t len, char* out) {
    static const char* H = "0123456789abcdef";
    for (size_t i = 0; i < len; i++) {
        out[i * 2] = H[(data[i] >> 4) & 0xF];
        out[i * 2 + 1] = H[data[i] & 0xF];
    }
    out[len * 2] = 0;
}

static void b64Encode(const uint8_t* data, size_t len, char* out) {
    static const char* T = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    size_t i = 0, o = 0;
    while (i + 3 <= len) {
        uint32_t v = ((uint32_t)data[i] << 16) | ((uint32_t)data[i + 1] << 8) | data[i + 2];
        out[o++] = T[(v >> 18) & 63];
        out[o++] = T[(v >> 12) & 63];
        out[o++] = T[(v >> 6) & 63];
        out[o++] = T[v & 63];
        i += 3;
    }
    size_t rem = len - i;
    if (rem == 1) {
        uint32_t v = (uint32_t)data[i] << 16;
        out[o++] = T[(v >> 18) & 63];
        out[o++] = T[(v >> 12) & 63];
        out[o++] = '=';
        out[o++] = '=';
    } else if (rem == 2) {
        uint32_t v = ((uint32_t)data[i] << 16) | ((uint32_t)data[i + 1] << 8);
        out[o++] = T[(v >> 18) & 63];
        out[o++] = T[(v >> 12) & 63];
        out[o++] = T[(v >> 6) & 63];
        out[o++] = '=';
    }
    out[o] = 0;
}

static void handleLine(char* line, char* resp, size_t rsz) {
    char cmd[32] = {0};
    if (sscanf(line, "%31s", cmd) != 1) {
        snprintf(resp, rsz, "{\"ok\":false,\"error\":\"empty\"}");
        return;
    }
    if (!strcasecmp(cmd, "PING")) {
        snprintf(resp, rsz, "{\"ok\":true}");
        return;
    }
    if (!strcasecmp(cmd, "INFO")) {
        pthread_mutex_lock(&gMutex);
        uint32_t frames = gCore ? gCore->frameCounter(gCore) : 0;
        pthread_mutex_unlock(&gMutex);
        snprintf(resp, rsz,
                 "{\"ok\":true,\"frames\":%u,\"width\":%u,\"height\":%u,"
                 "\"sdl\":%s,\"window\":%s,\"scale\":%d}",
                 frames, gWidth, gHeight,
#ifdef HAVE_SDL2
                 "true",
#else
                 "false",
#endif
                 gSdlReady ? "true" : "false", gScale);
        return;
    }
    if (!strcasecmp(cmd, "DIALOG_OPEN")) {
        int white = 0, total = 0;
        pthread_mutex_lock(&gMutex);
        if (gVideo) {
            for (unsigned y = 132; y < 157; y += 2) {
                for (unsigned x = 16; x < 225 && x < gWidth; x += 4) {
                    uint32_t c = (uint32_t)gVideo[y * gWidth + x];
                    int r = (int)(c & 0xFF), g = (int)((c >> 8) & 0xFF), b = (int)((c >> 16) & 0xFF);
                    total++;
                    if (r > 210 && g > 210 && b > 200) white++;
                }
            }
        }
        pthread_mutex_unlock(&gMutex);
        bool open = total > 0 && white * 100 > total * 45;
        snprintf(resp, rsz, "{\"ok\":true,\"open\":%s}", open ? "true" : "false");
        return;
    }
    if (!strcasecmp(cmd, "MENU_OPEN")) {
        /* Gen 3 start menu: white panel at the top-right of the screen
         * (approx x=168..232, y=6..100 on the 240x160 GBA frame). */
        int white = 0, total = 0;
        pthread_mutex_lock(&gMutex);
        if (gVideo) {
            for (unsigned y = 6; y < 100 && y < gHeight; y += 2) {
                for (unsigned x = 168; x < 232 && x < gWidth; x += 2) {
                    uint32_t c = (uint32_t)gVideo[y * gWidth + x];
                    int r = (int)(c & 0xFF), g = (int)((c >> 8) & 0xFF), b = (int)((c >> 16) & 0xFF);
                    total++;
                    if (r > 210 && g > 210 && b > 200) white++;
                }
            }
        }
        pthread_mutex_unlock(&gMutex);
        bool open = total > 0 && white * 100 > total * 50;
        snprintf(resp, rsz, "{\"ok\":true,\"open\":%s}", open ? "true" : "false");
        return;
    }
    if (!strcasecmp(cmd, "FRAME")) {
        /* Raw RGB frame (base64). Small enough for polling; callers scale. */
        size_t px = (size_t)gWidth * gHeight;
        if (!gVideo || px == 0 || px * 3 > 300000) {
            snprintf(resp, rsz, "{\"ok\":false,\"error\":\"frame too large\"}");
            return;
        }
        static __thread unsigned char rgb[300000];
        static __thread char b64[400004];
        uint32_t frames = 0;
        pthread_mutex_lock(&gMutex);
        for (size_t i = 0; i < px; i++) {
            uint32_t c = (uint32_t)gVideo[i];
            rgb[i * 3 + 0] = (unsigned char)(c & 0xFF);
            rgb[i * 3 + 1] = (unsigned char)((c >> 8) & 0xFF);
            rgb[i * 3 + 2] = (unsigned char)((c >> 16) & 0xFF);
        }
        if (gCore) frames = gCore->frameCounter(gCore);
        pthread_mutex_unlock(&gMutex);
        b64Encode(rgb, px * 3, b64);
        snprintf(resp, rsz, "{\"ok\":true,\"frame\":%u,\"width\":%u,\"height\":%u,\"rgb\":\"%s\"}",
                 frames, gWidth, gHeight, b64);
        return;
    }
    if (!strcasecmp(cmd, "READ")) {
        unsigned long addr = 0;
        int len = 0;
        if (sscanf(line, "%*s %lx %d", &addr, &len) != 2 || len < 0 || len > 32768) {
            snprintf(resp, rsz, "{\"ok\":false,\"error\":\"bad read\"}");
            return;
        }
        static __thread uint8_t buf[32768];
        static __thread char hex[65537];
        int got = 0;
        pthread_mutex_lock(&gMutex);
        if (gCore) {
            size_t avail = 0;
            uint8_t* base = mCoreGetMemoryBlock(gCore, (uint32_t)addr, &avail);
            if (base && (int)avail >= len) {
                memcpy(buf, base, len);
                got = len;
            } else {
                for (int i = 0; i < len; i++)
                    buf[i] = (uint8_t)gCore->busRead8(gCore, (uint32_t)(addr + i));
                got = len;
            }
        }
        pthread_mutex_unlock(&gMutex);
        if (got != len) {
            snprintf(resp, rsz, "{\"ok\":false,\"error\":\"core unavailable\"}");
            return;
        }
        hexEncode(buf, (size_t)len, hex);
        snprintf(resp, rsz, "{\"ok\":true,\"hex\":\"%s\"}", hex);
        return;
    }
    if (!strcasecmp(cmd, "RUN")) {
        int frames = 0;
        if (sscanf(line, "%*s %d", &frames) != 1 || frames < 0 || frames > 100000) {
            snprintf(resp, rsz, "{\"ok\":false,\"error\":\"bad run\"}");
            return;
        }
        pthread_mutex_lock(&gMutex);
        if (gCore) {
            gCore->setKeys(gCore, (uint32_t)(gKeys | gKeysWin));
            for (int i = 0; i < frames; i++) gCore->runFrame(gCore);
        }
        uint32_t fc = gCore ? gCore->frameCounter(gCore) : 0;
        pthread_mutex_unlock(&gMutex);
        snprintf(resp, rsz, "{\"ok\":true,\"frames\":%u}", fc);
        return;
    }
    if (!strcasecmp(cmd, "KEY")) {
        char key[32] = {0};
        int frames = 8;
        if (sscanf(line, "%*s %31s %d", key, &frames) != 2 || frames < 0 || frames > 600) {
            snprintf(resp, rsz, "{\"ok\":false,\"error\":\"bad key\"}");
            return;
        }
        if (!strcasecmp(key, "WAIT") || !strcasecmp(key, "NONE")) {
            sleepMs(frames * (1000.0 / 59.7275));
            snprintf(resp, rsz, "{\"ok\":true}");
            return;
        }
        uint32_t bit = keyBit(key);
        if (!bit) {
            snprintf(resp, rsz, "{\"ok\":false,\"error\":\"unknown key\"}");
            return;
        }
        pthread_mutex_lock(&gKeyMutex);
        gKeys = bit;
        sleepMs(frames * (1000.0 / 59.7275));
        gKeys = 0;
        sleepMs(2 * (1000.0 / 59.7275));
        pthread_mutex_unlock(&gKeyMutex);
        snprintf(resp, rsz, "{\"ok\":true}");
        return;
    }
    if (!strcasecmp(cmd, "RUN_TO")) {
        /* test/dev helper: run N frames ignoring real-time pacing */
        int frames = 0;
        if (sscanf(line, "%*s %d", &frames) != 1) frames = 0;
        pthread_mutex_lock(&gMutex);
        for (int i = 0; i < frames && gCore; i++) gCore->runFrame(gCore);
        pthread_mutex_unlock(&gMutex);
        snprintf(resp, rsz, "{\"ok\":true}");
        return;
    }
    if (!strcasecmp(cmd, "SCREENSHOT")) {
        /* Path is the rest of the line (may contain spaces on Windows/macOS). */
        const char* p = line;
        while (*p && *p != ' ' && *p != '\t') p++;
        while (*p == ' ' || *p == '\t') p++;
        char path[900] = {0};
        snprintf(path, sizeof(path), "%s", p);
        size_t plen = strlen(path);
        while (plen > 0 && (path[plen - 1] == '\r' || path[plen - 1] == '\n' ||
                            path[plen - 1] == ' ' || path[plen - 1] == '\t')) {
            path[--plen] = 0;
        }
        if (plen == 0) {
            snprintf(resp, rsz, "{\"ok\":false,\"error\":\"bad path\"}");
            return;
        }
        pthread_mutex_lock(&gMutex);
        bool ok = writePpm(path);
        pthread_mutex_unlock(&gMutex);
        snprintf(resp, rsz, ok ? "{\"ok\":true}" : "{\"ok\":false,\"error\":\"screenshot failed\"}");
        return;
    }
    if (!strcasecmp(cmd, "SAVE_STATE") || !strcasecmp(cmd, "LOAD_STATE")) {
        int slot = 0;
        if (sscanf(line, "%*s %d", &slot) != 1) slot = 0;
        if (slot < 0 || slot > 9) slot = 0;
        char path[1100];
        bool write = !strcasecmp(cmd, "SAVE_STATE");
        bool ok = false;
        if (statePath(slot, write, path, sizeof(path))) {
            pthread_mutex_lock(&gMutex);
            struct VFile* vf = VFileOpen(path, write ? (O_CREAT | O_RDWR | O_TRUNC) : O_RDONLY);
            if (vf && gCore) {
                ok = write ? mCoreSaveStateNamed(gCore, vf, SAVESTATE_ALL)
                           : mCoreLoadStateNamed(gCore, vf, SAVESTATE_ALL);
            }
            if (vf) vf->close(vf);
            pthread_mutex_unlock(&gMutex);
        }
        snprintf(resp, rsz, ok ? "{\"ok\":true}" : "{\"ok\":false,\"error\":\"state failed\"}");
        return;
    }
    if (!strcasecmp(cmd, "RESET")) {
        pthread_mutex_lock(&gMutex);
        if (gCore) gCore->reset(gCore);
        pthread_mutex_unlock(&gMutex);
        snprintf(resp, rsz, "{\"ok\":true}");
        return;
    }
    if (!strcasecmp(cmd, "FLUSH_SAVE")) {
        pthread_mutex_lock(&gMutex);
        flushSave();
        pthread_mutex_unlock(&gMutex);
        snprintf(resp, rsz, "{\"ok\":true}");
        return;
    }
    if (!strcasecmp(cmd, "QUIT")) {
        pthread_mutex_lock(&gMutex);
        flushSave();
        pthread_mutex_unlock(&gMutex);
        gRunning = 0;
        shutdownListen();
        snprintf(resp, rsz, "{\"ok\":true}");
        return;
    }
    snprintf(resp, rsz, "{\"ok\":false,\"error\":\"unknown cmd\"}");
}

/* One thread per client connection: the plugin engine polls memory while
 * the WebUI streams frames, so a single blocking connection is not enough. */
static void* clientLoop(void* arg) {
    int cfd = (int)(intptr_t)arg;
    char* line = malloc(8192);
    char* resp = malloc(420000);
    if (!line || !resp) {
        free(line);
        free(resp);
        close(cfd);
        return NULL;
    }
    size_t used = 0;
    while (gRunning) {
        if (used >= 8192 - 1) {
            /* Overlong line without newline: drop the buffer, keep serving. */
            used = 0;
            line[0] = 0;
        }
        ssize_t n = recv(cfd, line + used, 8192 - 1 - used, 0);
        if (n <= 0) break;
        used += (size_t)n;
        line[used] = 0;
        char* nl;
        while ((nl = strchr(line, '\n')) != NULL) {
            *nl = 0;
            handleLine(line, resp, 420000);
            size_t rlen = strlen(resp);
            resp[rlen] = '\n';
            size_t sent = 0;
            while (sent < rlen + 1) {
                ssize_t w = send(cfd, resp + sent, rlen + 1 - sent, MSG_NOSIGNAL);
                if (w <= 0) { used = 0; goto done; }
                sent += (size_t)w;
            }
            size_t rest = used - (size_t)(nl - line) - 1;
            memmove(line, nl + 1, rest);
            used = rest;
            line[used] = 0;
        }
    }
done:
    free(line);
    free(resp);
    close(cfd);
    return NULL;
}

static void* acceptThread(void* arg) {
    (void)arg;
    while (gRunning) {
        struct sockaddr_in caddr;
        socklen_t clen = sizeof(caddr);
        int cfd = accept(gListen, (struct sockaddr*)&caddr, &clen);
        if (cfd < 0) {
            if (errno == EINTR) continue;
            break;
        }
        pthread_t th;
        if (pthread_create(&th, NULL, clientLoop, (void*)(intptr_t)cfd) == 0)
            pthread_detach(th);
        else
            close(cfd);
    }
    return NULL;
}

#ifdef HAVE_SDL2
static uint32_t sdlScancodeBit(SDL_Scancode sc) {
    switch (sc) {
        case SDL_SCANCODE_Z: return 1u << 0;              /* A */
        case SDL_SCANCODE_X: return 1u << 1;              /* B */
        case SDL_SCANCODE_BACKSPACE:
        case SDL_SCANCODE_RSHIFT: return 1u << 2;         /* Select */
        case SDL_SCANCODE_RETURN:
        case SDL_SCANCODE_KP_ENTER: return 1u << 3;       /* Start */
        case SDL_SCANCODE_RIGHT: return 1u << 4;
        case SDL_SCANCODE_LEFT: return 1u << 5;
        case SDL_SCANCODE_UP: return 1u << 6;
        case SDL_SCANCODE_DOWN: return 1u << 7;
        case SDL_SCANCODE_S: return 1u << 8;              /* R */
        case SDL_SCANCODE_A: return 1u << 9;              /* L */
        default: return 0;
    }
}

static bool setupSdlWindow(void) {
    if (SDL_Init(SDL_INIT_VIDEO) != 0) {
        fprintf(stderr, "mGBA window unavailable: %s\n", SDL_GetError());
        return false;
    }
    int w = (int)gWidth * gScale, h = (int)gHeight * gScale;
    gWin = SDL_CreateWindow("KiraAI mGBA", SDL_WINDOWPOS_CENTERED, SDL_WINDOWPOS_CENTERED,
                            w, h, SDL_WINDOW_RESIZABLE);
    if (!gWin) {
        fprintf(stderr, "mGBA window create failed: %s\n", SDL_GetError());
        SDL_Quit();
        return false;
    }
    gRen = SDL_CreateRenderer(gWin, -1, SDL_RENDERER_ACCELERATED | SDL_RENDERER_PRESENTVSYNC);
    if (!gRen) gRen = SDL_CreateRenderer(gWin, -1, SDL_RENDERER_SOFTWARE);
    if (!gRen) {
        fprintf(stderr, "mGBA renderer failed: %s\n", SDL_GetError());
        SDL_DestroyWindow(gWin);
        gWin = NULL;
        SDL_Quit();
        return false;
    }
    SDL_RenderSetLogicalSize(gRen, (int)gWidth, (int)gHeight);
    gTex = SDL_CreateTexture(gRen, SDL_PIXELFORMAT_ABGR8888, SDL_TEXTUREACCESS_STREAMING,
                             (int)gWidth, (int)gHeight);
    if (!gTex) {
        fprintf(stderr, "mGBA texture failed: %s\n", SDL_GetError());
        SDL_DestroyRenderer(gRen);
        SDL_DestroyWindow(gWin);
        gRen = NULL;
        gWin = NULL;
        SDL_Quit();
        return false;
    }
    return true;
}

static void sdlLoop(void) {
    while (gRunning) {
        SDL_Event ev;
        while (SDL_PollEvent(&ev)) {
            if (ev.type == SDL_QUIT) {
                gRunning = 0;
                shutdownListen();
                break;
            }
            if (ev.type == SDL_KEYDOWN || ev.type == SDL_KEYUP) {
                uint32_t bit = sdlScancodeBit(ev.key.keysym.scancode);
                if (bit) {
                    if (ev.type == SDL_KEYDOWN) gKeysWin |= bit;
                    else gKeysWin &= ~bit;
                }
            }
            if (ev.type == SDL_WINDOWEVENT && ev.window.event == SDL_WINDOWEVENT_CLOSE) {
                gRunning = 0;
                shutdownListen();
                break;
            }
        }
        pthread_mutex_lock(&gMutex);
        if (gVideo) SDL_UpdateTexture(gTex, NULL, gVideo, (int)gWidth * (int)sizeof(color_t));
        pthread_mutex_unlock(&gMutex);
        SDL_RenderClear(gRen);
        SDL_RenderCopy(gRen, gTex, NULL, NULL);
        SDL_RenderPresent(gRen);
        sleepMs(4.0);
    }
    if (gTex) SDL_DestroyTexture(gTex);
    if (gRen) SDL_DestroyRenderer(gRen);
    if (gWin) SDL_DestroyWindow(gWin);
    SDL_Quit();
    gTex = NULL; gRen = NULL; gWin = NULL;
}
#endif

int main(int argc, char** argv) {
    const char* rom = NULL;
    int port = 9999;
    gSavePath[0] = 0;
    gStateDir[0] = 0;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--rom") && i + 1 < argc) rom = argv[++i];
        else if (!strcmp(argv[i], "--port") && i + 1 < argc) port = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--save") && i + 1 < argc) snprintf(gSavePath, sizeof(gSavePath), "%s", argv[++i]);
        else if (!strcmp(argv[i], "--state-dir") && i + 1 < argc) snprintf(gStateDir, sizeof(gStateDir), "%s", argv[++i]);
        else if (!strcmp(argv[i], "--window")) gWindowRequested = 1;
        else if (!strcmp(argv[i], "--scale") && i + 1 < argc) {
            int s = atoi(argv[++i]);
            if (s >= 1 && s <= 8) gScale = s;
        }
    }
    if (!rom) {
        fprintf(stderr, "usage: mgba_bridge --rom FILE.gba --port PORT [--save FILE.sav] [--state-dir DIR] [--window] [--scale N]\n");
        return 2;
    }
    signal(SIGINT, onSignal);
    signal(SIGTERM, onSignal);
    signal(SIGPIPE, SIG_IGN);

    gCore = mCoreFind(rom);
    if (!gCore) {
        fprintf(stderr, "mGBA: core not found for %s\n", rom);
        return 3;
    }
    if (!gCore->init(gCore)) {
        fprintf(stderr, "mGBA: core init failed\n");
        return 4;
    }
    gCore->desiredVideoDimensions(gCore, &gWidth, &gHeight);
    gVideo = calloc((size_t)gWidth * gHeight, sizeof(color_t));
    if (!gVideo) return 5;
    gCore->setVideoBuffer(gCore, gVideo, gWidth);
    mCoreInitConfig(gCore, "kira-mgba");
    mCoreConfigSetDefaultIntValue(&gCore->config, "logLevel", 0);
    mCoreLoadConfig(gCore);
    if (!mCoreLoadFile(gCore, rom)) {
        fprintf(stderr, "mGBA: failed to load ROM %s\n", rom);
        return 6;
    }
    if (gSavePath[0]) {
        mCoreLoadSaveFile(gCore, gSavePath, false);
    }
    gCore->reset(gCore);

    int ls = socket(AF_INET, SOCK_STREAM, 0);
    if (ls < 0) {
        perror("socket");
        return 7;
    }
    int one = 1;
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (bind(ls, (struct sockaddr*)&addr, sizeof(addr)) < 0 || listen(ls, 8) < 0) {
        perror("bind/listen");
        return 8;
    }
    gListen = ls;
    fprintf(stdout, "READY port=%d rom=%s\n", port, rom);
    fflush(stdout);

    if (gWindowRequested) {
#ifdef HAVE_SDL2
        gSdlReady = setupSdlWindow() ? 1 : 0;
#else
        fprintf(stderr, "mGBA helper built without SDL2; running headless\n");
        gSdlReady = 0;
#endif
    }

    pthread_t emuTh, accTh;
    pthread_create(&emuTh, NULL, emuThread, NULL);
    pthread_create(&accTh, NULL, acceptThread, NULL);

    if (gSdlReady) {
#ifdef HAVE_SDL2
        sdlLoop();
#endif
    } else {
        while (gRunning) sleepMs(100);
    }
    gRunning = 0;
    shutdownListen();
    pthread_join(accTh, NULL);
    pthread_join(emuTh, NULL);
    pthread_mutex_lock(&gMutex);
    flushSave();
    if (gCore) {
        mCoreConfigDeinit(&gCore->config);
        gCore->deinit(gCore);
        gCore = NULL;
    }
    pthread_mutex_unlock(&gMutex);
    free(gVideo);
    return 0;
}
