// rio2pad: feed normal gamepads into Halo: Fireteam Raven in place of the RIO2 cabinet I/O board.
//
// The game reads every cabinet switch through one lookup function, sw_get(id) @0x61e890, which
// returns a pointer to a switch record whose int at +4 is "pressed". Player START switch ids live
// in g_start_ids[4] @0x16acc60 and TEST/DIAG ids in g_test_ids[3] @0x16acc70. We inline-hook
// sw_get and, for those ids, return a record marked pressed while the mapped pad button is held.
//
// Up to 4 pads: the Nth non-mouse /dev/input/js* device found is player N+1.
//   Start or A = that player's START     Back = TEST (any pad)     Y = insert coin (only with RIO2PAD_FREEPLAY=0)
//
// Build: build.sh (rio2pad.c + coop.c + coopnet.c + coopupnp.c + streamweb.c -> rio2pad.so)
// Env:   RIO2PAD_DEBUG=1      print button presses and pressed switch ids
//        RIO2PAD_SWLOG=file   every 5 s, write each switch id the game polled (with counts)
//        RIO2PAD_PROBE=id     hold switch <id> pressed 1 s out of every 4 s (to identify ids)
//        RIO2PAD_COIN=a,b,..  switch ids for player 1..4 coin (default: see g_coin_ids)
//        RIO2PAD_AUTOSTART=1  pulse P1 START every other second (testing)
//        RIO2PAD_CABTYPE=n    cabinet type to report (default 8 = 2-player IR guns; 3 = 4-player, needs 2 RIO2 boards)
//        RIO2PAD_GUNFEED=file light gun feed: a camera light gun driver writes one player's aim and buttons here
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/joystick.h>
#include <poll.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define SW_GET        0x61e890UL
#define SW_GET_JS_TGT 0x61ee68UL   // target of the "js" at the function entry
#define SW_GET_RESUME 0x61e89eUL   // first instruction after the 14 bytes we overwrite
#define G_START_IDS   ((volatile int *)0x16acc60UL)
#define G_TEST_IDS    ((volatile int *)0x16acc70UL)
#define SHUTDOWN_JOIN_CALL 0x46a34aUL  // "call thread_join_ms(&g_worker, 10000)" in the shutdown path
#define THREAD_JOIN_MS     0x91cd30UL
#define ENVELOPE_DLCLOSE   0x1f5cd80UL   // protection wrapper's own dlclose PLT stub

#define G_CABINET_TYPE ((volatile int *)0x1800e60UL)  // cached SysInfoGameCabinetType (1..13)

#define IRT_SET_CABTYPE 0xdd4bc0UL  // irt_systemSetCabinetType(t): t 7..11 sets gun count; we get t=0

#define IRT_GUN_CONNECTED 0xdd4b10UL  // int  irt_gun_connected(gun)            (16-byte stub)
#define IRT_GUN_AIM       0xdd6c60UL  // void irt_gun_aim(gun, float *x, float *y)  (80 bytes)

#define MAX_PADS 4
#define MAX_SW   0x800

// Xbox-layout button numbers (8BitDo, Xbox and most pads under xpad/hid-generic).
enum { PAD_A = 0, PAD_B = 1, PAD_X = 2, PAD_Y = 3, PAD_LB = 4, PAD_RB = 5, PAD_BACK = 6, PAD_START = 7 };

struct pad {
    int fd;
    char path[64];
    volatile int btn[32];
    volatile int axis[8];
    volatile long long coin_t;   // ms timestamp of the last Y press (coin pulse start)
    int sony;                    // PlayStation pad (hid-playstation / hid-sony): other button numbers
    int used;                    // a button or trigger was pressed since it was opened (light gun: slot claiming)
};
static struct pad g_pads[MAX_PADS] = {{-1}, {-1}, {-1}, {-1}};

static int g_debug, g_autostart, g_probe = -1, g_dumprec = -1;
static int g_probe_list[64], g_probe_n;   // RIO2PAD_PROBELIST="delay,id,id,...": press each id in turn
static time_t g_probe_t0;
static int g_probe_step = 6;              // RIO2PAD_PROBESTEP=s
static int g_coin_ids[MAX_PADS] = {570, 571, 602, 603};   // coin mech switch ids (probed: 570/571 add money; 4-player cabinet: 2nd board = ids + 32)
static volatile unsigned g_swcount[MAX_SW];
static signed char g_swstate[MAX_SW];
static FILE *g_inputlog;   // RIO2PAD_INPUTLOG=file: timestamped switch press/release edges
static const char *g_swlog;
static unsigned char g_fake[8][64];   // rotating fake switch records
static int g_fake_i;

typedef void *(*sw_get_fn)(int);
static sw_get_fn sw_get_orig;          // trampoline

static long long now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000LL + ts.tv_nsec / 1000000;
}

// Gun buttons as the cabinet I/O board reported them to the game's switch dispatcher (0x4ad80c):
// record +4 = new presses, +8 = new releases, +0xc = held. Reporting the level in +4 instead made the
// game see a fresh press every frame and never "held", so full-auto weapons (needler, plasma rifle)
// never got their automatic fire. One physical button can feed two logical ids, so the dispatcher may
// ask twice in one poll: edges are worked out once per poll (calls < 3 ms apart share them).
// RIO2PAD_GUNLEVEL=1 = old way.
#define SW_DISPATCH_RET 0x4ad811UL
// Gun switch ids -> player * 5 + role (role 2 trigger, 3 reload, 4 grenade; 0/1 unused), or -1.
// 2-player cabinet: guns 1/2 = 793..802, 5 each. 4-player cabinet (type 9): 793..812 (P3/P4 = 803..812)
// plus the 4-player board ids from the game's dispatcher table: board 1 = 586..596, board 2 = 618..628.
static int g_players4;
static void map_append_4p(void);
static int gun_index(int id)
{
    if (id >= 793 && id <= 802) return id - 793;
    if (g_players4 && id >= 803 && id <= 812) return id - 803 + 10;
    if (!g_players4) return -1;
    static const short m[][2] = {
        {586, 0}, {587, 1}, {590, 2}, {592, 3}, {591, 4},        // player 1
        {588, 5}, {589, 6}, {594, 7}, {596, 8}, {595, 9},        // player 2
        {618, 10}, {619, 11}, {622, 12}, {624, 13}, {623, 14},   // player 3
        {620, 15}, {621, 16}, {626, 17}, {628, 18}, {627, 19}};  // player 4
    for (unsigned i = 0; i < sizeof m / sizeof *m; i++) if (m[i][0] == id) return m[i][1];
    return -1;
}
static volatile unsigned g_coop_frame;
static int g_coop_mode;            // 0 live, 1 record, 2 replay, 3 online (coopnet.c)
static void gun_report(int id, int level, unsigned char *f)
{
    static int last[20], snap_p[20], snap_r[20], said;
    static double snap_t[20];
    static unsigned snap_f[20];
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    double t = ts.tv_sec * 1000.0 + ts.tv_nsec / 1e6;
    int k = gun_index(id);
    if (!said) { said = 1; fprintf(stderr, "[rio2pad] gun buttons: edge + held reporting (RIO2PAD_GUNLEVEL=1 = old way)\n"); }
    if (g_coop_mode ? snap_f[k] != g_coop_frame + 1 : t - snap_t[k] >= 3.0) {   // coop: once per game frame
        snap_f[k] = g_coop_frame + 1;
        snap_p[k] = level && !last[k];
        snap_r[k] = !level && last[k];
        last[k] = level;
        snap_t[k] = t;
    }
    ((int *)f)[1] = snap_p[k];
    ((int *)f)[2] = snap_r[k];
    ((int *)f)[3] = last[k];
}

// A coin mech gives one short pulse per coin; the game counts every poll that sees it closed.
// Light gun feed state (RIO2PAD_GUNFEED, see poll_gunfeed)
enum { GF_FIRE = 1, GF_RELOAD = 2, GF_GRENADE = 4, GF_START = 8, GF_COIN = 16 };
#define GUNFEED_MAGIC 0x4e555247u   /* the bytes "GRUN" read as a little-endian u32 */
static volatile int g_gun_p = -1;        // player index the gun feeds; -1 = no gun live
static volatile unsigned g_gun_btn;
static volatile long long g_gun_coin_t = -1000;
static volatile int g_pad_last = -1;     // player whose gamepad pressed something last
static int coin_pulse(int p) { return (g_pads[p].fd != -1 && now_ms() - g_pads[p].coin_t < 60) || (p == g_gun_p && now_ms() - g_gun_coin_t < 60); }

static float g_aim[MAX_PADS][2];   // per-player aim point, 0..1 across the screen (0,0 = top-left)
int rio2pad_aim_mode;               // exported: the overlay (ravenui.c) changes it live
float rio2pad_stick_speed = 0.25f;  // RIO2PAD_STICKSPEED; also changed live by the overlay
#define g_aim_mode rio2pad_aim_mode
// Mouse drives player 1: 0 off, 1 screen (pointer position = aim), 2 relative (pointer kept at the
// window centre, movement pushes the aim). RIO2PAD_MOUSE / RIO2PAD_MOUSESENS; overlay changes them live.
int rio2pad_mouse_mode = 1;
float rio2pad_mouse_sens = 1.0f;
static int g_mouse_owns;           // mouse moved last: it has player 1's aim
static volatile int g_mouse_btn[3]; // left fire, middle grenade, right reload

// ---- light gun feed (RIO2PAD_GUNFEED=file) ----
// A camera light gun driver (lightgun/polymega-gc01 with --feed) writes one player's aim and buttons into
// a small file, normally on a tmpfs (/run/user/<uid>/...), read by the pad thread every few ms. 32 bytes,
// little endian: u32 magic (the bytes "GRUN"), u32 seq, i32 player (1..4), u32 flags (1 = aim valid), f32 x, f32 y
// (0..1 across the picture as shown, 0,0 = top-left), u32 buttons (1 fire, 2 reload, 4 grenade, 8 start,
// 16 coin), u32 seq again (a torn read has seq != seq again and is skipped). The driver bumps seq at least
// 50 times a second; after 500 ms without a change the gun is dropped and its buttons released.
// While a gun is live the mouse aims for the player whose gamepad was used last (player 2 until then),
// not for the gun's player, so a second player can aim with a pad's gyro set to mouse in Steam Input.
static int gun_btn(int p, unsigned b) { return p == g_gun_p && (g_gun_btn & b); }
static int mouse_player(void)            // 0 = player 1 (always, unless a light gun is live)
{
    int g = g_gun_p, p = g_pad_last;
    if (g < 0) return 0;
    if (p >= 0 && p != g) return p;
    return g == 1 ? 0 : 1;
}

// Always report the guns as present (aim stays centred until that player's pad moves it), so the
// game never shows "gun missing" while a wireless pad is asleep.
static int gun_connected(int g) { return g >= 0 && g < MAX_PADS; }

// ravengfx.so (loaded after us) owns the picture state: raven_view (hybrid 4-player view, see
// ravengfx.c) and the game resolution. Looked up by name; 0 while it does not exist.
static int g_zero;
static int *gfx_int(int **cache, const char *name)
{
    if (!*cache) { int *p = dlsym(RTLD_DEFAULT, name); if (!p) return &g_zero; *cache = p; }
    return *cache;
}
static int *c_view, *c_resw, *c_resh;
#define RAVEN_VIEW   (*gfx_int(&c_view, "raven_view"))
#define GFX_RES_W    (*gfx_int(&c_resw, "ravengfx_res_w"))
#define GFX_RES_H    (*gfx_int(&c_resh, "ravengfx_res_h"))

static int g_coop_mode_get(void);
static float g_coop_aim_get(int g, int k);
static void gun_aim(int g, float *x, float *y)
{
    if (!x || !y) return;
    if (!gun_connected(g)) { *x = *y = -1.0f; return; }   // -1,-1 = "not aiming at the screen"
    float ax = g_aim[g][0], ay = g_aim[g][1];
    if (g_coop_mode_get()) { ax = g_coop_aim_get(g, 0); ay = g_coop_aim_get(g, 1); }
    // hybrid menu view shows only the left half: keep every cursor inside it (also the stored aim,
    // so a stick does not drift on into the hidden half)
    // Coop: done in coop_sample_live instead, before the input is shared - the view changes when
    // this PC draws, a frame apart on two PCs, so clamping here desynced them.
    if (!g_coop_mode_get() && RAVEN_VIEW == 1 && ax > 0.5f) ax = g_aim[g][0] = 0.5f;
    *x = ax;
    *y = 1.0f - ay;   // game's y runs bottom-to-top; ours (and the stick's) top-to-bottom
}

static volatile int g_pads_muted;   // browser player connected + game window in the background
static int btn(int p, int b) { return g_pads[p].fd != -1 && (!g_pads_muted || g_pads[p].fd == -3) && g_pads[p].btn[b]; }
// Keyboard (game window focused, F1 menu closed), same keys as Windows: Enter/1 = P1 START,
// 2 = P2 START, F2 = TEST, Space = P1 fire, R = P1 reload, G = P1 grenade, arrows = P1 aim.
enum { KB_START1 = 1, KB_START2 = 2, KB_TEST = 4, KB_FIRE = 8, KB_RELOAD = 16, KB_GRENADE = 32,
       KB_LEFT = 64, KB_RIGHT = 128, KB_UP = 256, KB_DOWN = 512 };
static volatile int g_kb;

static int g_skipboot;
static time_t g_t_start;
// Same test as the game's proc_running(name) @0x5aa050, done here without calling game code (calling
// it this early hung boot): 64 proc slots at 0x1dd78c0, 0x448 bytes each, name at +0, bit 0 of +0x28 = live.
static int PROC_RUNNING(const char *name)
{
    for (int i = 0; i < 64; i++) {
        const char *slot = (const char *)(0x1dd78c0UL + i * 0x448UL);
        if ((slot[0x28] & 1) && !strncmp(slot, name, 0x28)) return 1;
    }
    return 0;
}

// RIO2PAD_SKIPBOOT: boot screens (file test, "Press START or DIAG to skip") run before the attract
// proc exists. Pulse the file-test START id until attract (AtProc) is first seen, then never again.
static int boot_start_pulse(void)
{
    static int done;
    if (!g_skipboot || done) return 0;
    if (PROC_RUNNING("AtProc")) { done = 1; fprintf(stderr, "[rio2pad] skipboot: attract reached\n"); return 0; }
    return (now_ms() / 250) & 1;
}

static int start_pressed(int p)
{
    if (p == 0 && g_autostart && (time(NULL) & 1) && !(g_probe_n && time(NULL) >= g_probe_t0)) return 1;
    return btn(p, PAD_START) || (p == 0 && (g_kb & KB_START1)) || (p == 1 && (g_kb & KB_START2)) || gun_btn(p, GF_START);
}

// RT: xpad reports it as axis 5 (-32767 released .. 32767 full); some modes give button 9/11 instead.
// Player records: 0x1c0c7c0 + slot * 0x250 (see 0x418bc0); byte 0 is the state, 2 = "press START to
// continue" countdown (set @0x4271ec). Gun 1 is slot 0, gun 2 is slot 3.
#define PLAYER_STATE(slot) (*(volatile unsigned char *)(0x1c0c7c0UL + (slot) * 0x250UL))
static int in_continue(int p)
{
    int s = PLAYER_STATE(p == 0 ? 0 : 3);
    static int prev[MAX_PADS] = {-1, -1, -1, -1};
    if (p < MAX_PADS && s != prev[p]) { fprintf(stderr, "[rio2pad] P%d state %d\n", p + 1, s); prev[p] = s; }
    return s == 2;
}

// Shooting during the continue countdown speeds it up, so a held trigger at the moment of death
// skipped straight to game over. Ignore the trigger until the trigger is let go after the countdown.
static int in_trig(int p);
static int trigger_pressed(int p)
{
    static int block[MAX_PADS];
    int down = in_trig(p);
    if (getenv("RIO2PAD_CONTINUESHOOT")) return down;
    if (in_continue(p)) { block[p] = 1; return 0; }
    if (block[p] && down) return 0;   // still held from the countdown
    block[p] = 0;
    return down;
}

static int test_pressed(void)
{
    for (int p = 0; p < MAX_PADS; p++)
        if (btn(p, PAD_BACK)) return 1;
    return !!(g_kb & KB_TEST);
}

// ---- coop: one input snapshot per simulation frame, recorded, replayed or sent online ----
// Same as win/rio2pad_win.c: RIO2PAD_RECORD=file writes every frame's snapshot, RIO2PAD_REPLAY=file
// feeds it back, RAVEN_COOP=host|join:addr plays online (coopnet.c). In these modes sw_get / gun_aim
// serve the snapshot taken at the frame start (coop.c calls rio2pad_coop_frame from the game's
// frame-time update), so input only changes on frame boundaries.
void coopnet_preconnect(void);
#include "win/coop.h"
enum { CI_START = 1, CI_TRIG = 2, CI_RELOAD = 4, CI_GREN = 8, CI_TEST = 16, CI_COIN = 32 };
static struct coop_in g_ci;
static FILE *g_coop_f;
static const char REC_MAGIC[8] = "RVREC01";

static int live_trig(int p)   { return (g_pads[p].fd != -1 && (!g_pads_muted || g_pads[p].fd == -3) && g_pads[p].axis[5] > 0) || (p == mouse_player() && g_mouse_btn[0]) || (p == 0 && (g_kb & KB_FIRE)) || gun_btn(p, GF_FIRE); }
static int live_reload(int p) { return btn(p, PAD_RB) || (p == mouse_player() && g_mouse_btn[2]) || (p == 0 && (g_kb & KB_RELOAD)) || gun_btn(p, GF_RELOAD); }
static int live_gren(int p)   { return (g_pads[p].fd != -1 && (!g_pads_muted || g_pads[p].fd == -3) && g_pads[p].axis[2] > 0) || (p == mouse_player() && g_mouse_btn[1]) || (p == 0 && (g_kb & KB_GRENADE)) || gun_btn(p, GF_GRENADE); }

static void coop_sample_live(struct coop_in *c)
{
    memset(c, 0, sizeof *c);
    for (int p = 0; p < MAX_PADS; p++) {
        uint8_t b = 0;
        if (start_pressed(p) || (p == 0 && boot_start_pulse())) b |= CI_START;
        if (live_trig(p)) b |= CI_TRIG;
        if (live_reload(p)) b |= CI_RELOAD;
        if (live_gren(p)) b |= CI_GREN;
        if (p == 0 && test_pressed()) b |= CI_TEST;
        if (coin_pulse(p)) b |= CI_COIN;
        c->bits[p] = b;
        if (RAVEN_VIEW == 1 && g_aim[p][0] > 0.5f) g_aim[p][0] = 0.5f;   // hybrid menu: left half only
        c->aim[p][0] = g_aim[p][0];
        c->aim[p][1] = g_aim[p][1];
    }
}

int rio2pad_coop_mode(void) { return g_coop_mode; }
static int g_coop_mode_get(void) { return g_coop_mode && g_coop_frame; }
static float g_coop_aim_get(int g, int k) { return g_ci.aim[g][k]; }
float rio2pad_coop_aim(int g, int k) { return g_ci.aim[g][k]; }
unsigned rio2pad_coop_frame_no(void) { return g_coop_frame; }

void rio2pad_coop_frame(unsigned frame)
{
    struct coop_in c;
    if (g_players4) map_append_4p();
    if (g_coop_mode == 2) {
        unsigned f;
        if (fread(&f, 4, 1, g_coop_f) == 1 && fread(&c, sizeof c, 1, g_coop_f) == 1) {
            if (f != frame) fprintf(stderr, "[coop] replay frame mismatch: file %u, game %u\n", f, frame);
        } else {
            static int said;
            if (!said++) fprintf(stderr, "[coop] replay file ended at frame %u, inputs released\n", frame);
            memset(&c, 0, sizeof c);
            for (int p = 0; p < MAX_PADS; p++) c.aim[p][0] = c.aim[p][1] = 0.5f;
        }
    } else if (g_coop_mode == 3) {   // online: this PC's first pad / mouse / keyboard is its player
        coop_sample_live(&c);
        coopnet_frame(frame, c.bits[0], c.aim[0][0], c.aim[0][1], &c);
    } else {
        coop_sample_live(&c);
        if (g_coop_mode == 1) {
            fwrite(&frame, 4, 1, g_coop_f);
            fwrite(&c, sizeof c, 1, g_coop_f);
            if ((frame & 63) == 0) fflush(g_coop_f);
        }
    }
    g_ci = c;
    g_coop_frame = frame;
    static FILE *inlog; static int inl = -1;   // debug: RAVEN_INLOG=file, every frame's shared input
    if (inl < 0) inl = (inlog = getenv("RAVEN_INLOG") ? fopen(getenv("RAVEN_INLOG"), "w") : NULL) != NULL;
    if (inlog) {
        fprintf(inlog, "%u", frame);
        for (int p = 0; p < 4; p++) fprintf(inlog, " %02x %.5f %.5f", c.bits[p], c.aim[p][0], c.aim[p][1]);
        fputc('\n', inlog);
        if ((frame & 63) == 0) fflush(inlog);
    }
}

static void coop_open(void)
{
    const char *rec = getenv("RIO2PAD_RECORD"), *rep = getenv("RIO2PAD_REPLAY");
    coopnet_init();
    if (coopnet_active()) { g_coop_mode = 3; return; }
    if (rep) {
        g_coop_f = fopen(rep, "rb");
        char m[8];
        if (!g_coop_f || fread(m, 8, 1, g_coop_f) != 1 || memcmp(m, REC_MAGIC, 8)) {
            fprintf(stderr, "[coop] cannot replay %s (missing or not a recording)\n", rep);
            if (g_coop_f) fclose(g_coop_f);
            g_coop_f = NULL;
            return;
        }
        g_coop_mode = 2;
        fprintf(stderr, "[coop] replaying inputs from %s\n", rep);
    } else if (rec) {
        g_coop_f = fopen(rec, "wb");
        if (!g_coop_f) { fprintf(stderr, "[coop] cannot write %s\n", rec); return; }
        fwrite(REC_MAGIC, 8, 1, g_coop_f);
        g_coop_mode = 1;
        fprintf(stderr, "[coop] recording inputs to %s\n", rec);
    }
}

// Inputs as the game hooks see them: the frame snapshot in coop modes, live otherwise.
static int ci(int p, int bit) { return (g_ci.bits[p] & bit) != 0; }
static int coop_on(void) { return g_coop_mode && g_coop_frame; }
static int in_start(int p)  { return coop_on() ? ci(p, CI_START) : start_pressed(p) || (p == 0 && boot_start_pulse()); }
static int in_trig(int p)   { return coop_on() ? ci(p, CI_TRIG) : live_trig(p); }
static int in_reload(int p) { return coop_on() ? ci(p, CI_RELOAD) : live_reload(p); }
static int in_gren(int p)   { return coop_on() ? ci(p, CI_GREN) : live_gren(p); }
static int in_test(void)    { return coop_on() ? ci(0, CI_TEST) : test_pressed(); }
static int in_coin(int p)   { return coop_on() ? ci(p, CI_COIN) : coin_pulse(p); }

#define IRT_SET_CABTYPE_FN ((int (*)(int))IRT_SET_CABTYPE)

static void *sw_get_hook(int id)
{
    unsigned long caller = (unsigned long)__builtin_return_address(0);
    void *rec = sw_get_orig(id);
    int pressed = -1;

    if (id >= 0 && id < MAX_SW) g_swcount[id]++;
    if (g_dumprec >= 0 && id == g_dumprec && rec) {     // RIO2PAD_DUMPREC=id: show the raw record
        static time_t last;
        if (time(NULL) != last) {
            last = time(NULL);
            fprintf(stderr, "[rio2pad] rec %d @%p:", id, rec);
            for (int i = 0; i < 16; i++) fprintf(stderr, " %08x", ((unsigned *)rec)[i]);
            fprintf(stderr, "\n");
        }
    }
    // 4-player cabinet: the game never runs irt_systemSetCabinetType itself there, so the gun count
    // (0x1f392d0) stays 0 and the per-frame gun poll (aim) does nothing. Run it once (patched: 4 guns).
    if (g_players4 && *(volatile int *)0x1f392d0UL == 0) {
        IRT_SET_CABTYPE_FN(10);
        fprintf(stderr, "[rio2pad] 4-player cabinet: gun count set to %d\n", *(volatile int *)0x1f392d0UL);
    }
    for (int i = 0; i < 4; i++)
        if (G_START_IDS[i] && id == G_START_IDS[i]) pressed = in_start(i);
    // Gun cabinet (type 8) candidates, all driven from pad 1 while we narrow them down:
    // Button-test build: one candidate switch per pad-1 button.
    // Gun buttons, 5 per gun (gun 1 = 793..797, gun 2 = 798..802). Decoded from the type-8 remap
    // table built @0x41c8a0 and the per-player handlers registered @0x42cde0..0x42ce94:
    //   +2 -> logical 0x208+12p: trigger (fire, menu select, calibration)
    //   +3 -> logical 0x209+12p: reload button (handler 0x42c030, "gun%i_reload"/"reload_held")
    //   +4 -> logical 0x20a+12p: grenade (handler 0x42ef10, "gun%dGrenadeKick")
    //   +0/+1 have no physical record in sw_get and no gameplay handler; keep them released.
    if (gun_index(id) >= 0) {
        int p = gun_index(id) / 5, k = gun_index(id) % 5;
        pressed = 0;
        if (k == 2) pressed = trigger_pressed(p);   // RT / left click / Space
        if (k == 3) pressed = in_reload(p);         // RB / right click / R
        if (k == 4) pressed = in_gren(p);           // LT / middle click / G
    }
    // Player START in the gun cabinet: the type-8 remap sends 581 -> logical 0x24e and 582 -> 0x251,
    // and the game reads "Player N Start" as logical 0x24e + slot (gun 2 is slot 3). Same switch
    // also skips cutscenes and confirms calibration.
    if (id == 581) pressed = in_start(0);
    if (id == 582) pressed = in_start(1);
    for (int i = 0; i < 3; i++)
        if (G_TEST_IDS[i] && id == G_TEST_IDS[i]) pressed = in_test();
    for (int i = 0; i < MAX_PADS; i++)
        if (g_coin_ids[i] >= 0 && id == g_coin_ids[i]) pressed = in_coin(i);
    if (id == g_probe) pressed = (time(NULL) % 4) == 0;
    if (g_probe_n && time(NULL) >= g_probe_t0) {           // cycle: each listed id gets g_probe_step s, pressed in 1st s
        long k = (time(NULL) - g_probe_t0) / g_probe_step;
        if (k < g_probe_n && id == g_probe_list[k]) pressed = ((time(NULL) - g_probe_t0) % g_probe_step) == 0;
    }
    if (pressed < 0)
        return rec;
    if (id >= 0 && id < MAX_SW && pressed != g_swstate[id]) {   // log every press/release edge
        g_swstate[id] = pressed;
        if (g_inputlog) {
            time_t t = time(NULL);
            char ts[16];
            strftime(ts, sizeof ts, "%H:%M:%S", localtime(&t));
            fprintf(g_inputlog, "%s f%u switch %d %s\n", ts, g_coop_frame, id, pressed ? "DOWN" : "up");
            fflush(g_inputlog);
        }
    }

    unsigned char *f = g_fake[g_fake_i++ & 7];
    if (rec) memcpy(f, rec, sizeof g_fake[0]);
    else     memset(f, 0, sizeof g_fake[0]);
    if (gun_index(id) >= 0 && caller == SW_DISPATCH_RET && !getenv("RIO2PAD_GUNLEVEL")) gun_report(id, pressed, f);
    else ((int *)f)[1] = pressed;
    if (g_debug && pressed) fprintf(stderr, "[rio2pad] switch %d -> pressed\n", id);
    return f;
}

static void write_abs_jmp(unsigned char *p, uint64_t target)
{
    p[0] = 0xff; p[1] = 0x25; memset(p + 2, 0, 4);   // jmp *0(%rip)
    memcpy(p + 6, &target, 8);
}

// Browser stream (streamweb.c): a friend in a browser owns player p's slot (p = 1..3). Their buttons
// become a virtual pad (fd -3). While a browser holds a spot and the game window is in the background,
// this PC's own pads are ignored: a pad plugged into this PC would otherwise drive P1 AND the browser's player.
#include "streamweb.h"
static float g_remote_aim[MAX_PADS][2] = {{-1, 0}, {-1, 0}, {-1, 0}, {-1, 0}};
static int our_window_focused(void);
static void poll_browser(void)
{
    if (!streamweb_active()) return;
    int mute = streamweb_players() > 0 && !our_window_focused();
    if (mute != g_pads_muted) { fprintf(stderr, "[rio2pad] host pads %s\n", mute ? "ignored: a browser player is connected and the game window is in the background" : "back on"); g_pads_muted = mute; }
    for (int p = 1; p < MAX_PADS; p++) {
        struct streampad st = {0};
        float rx, ry;
        int on = streamweb_pad(p, &st, &rx, &ry);
        g_remote_aim[p][0] = -1;
        if (!on) { if (g_pads[p].fd == -3) { g_pads[p].fd = -1; fprintf(stderr, "[rio2pad] player %d: browser left\n", p + 1); } continue; }
        if (g_pads[p].fd >= 0) continue;   // a real pad already has this slot
        if (g_pads[p].fd != -3) { g_pads[p].fd = -3; snprintf(g_pads[p].path, sizeof g_pads[p].path, "browser"); fprintf(stderr, "[rio2pad] player %d = browser player\n", p + 1); }
        g_remote_aim[p][0] = rx; g_remote_aim[p][1] = ry;
        g_pads[p].btn[PAD_START] = !!(st.buttons & 8);
        g_pads[p].btn[PAD_BACK] = !!(st.buttons & 16);
        g_pads[p].btn[PAD_RB] = !!(st.buttons & 2);
        g_pads[p].axis[5] = st.buttons & 1 ? 32767 : -32767;
        g_pads[p].axis[2] = st.buttons & 4 ? 32767 : -32767;
        for (int a = 0; a < 2; a++) g_pads[p].axis[a] = g_pads[p].axis[3 + a] = 0;
    }
}

// Light gun feed: read the driver's file (see RIO2PAD_GUNFEED above). Called from update_aim.
static void poll_gunfeed(void)
{
    static const char *path; static int fd = -2; static unsigned last_seq; static long long last_change = -100000, last_open = -100000;
    if (fd == -2) { path = getenv("RIO2PAD_GUNFEED"); fd = -1; if (path && *path) fprintf(stderr, "[rio2pad] light gun feed: %s\n", path); }
    if (!path || !*path) return;
    long long t = now_ms();
    if (fd < 0 && t - last_open >= 1000) { last_open = t; fd = open(path, O_RDONLY | O_CLOEXEC); }
    if (fd >= 0) {
        struct { uint32_t magic, seq; int32_t player; uint32_t flags; float x, y; uint32_t buttons, seq2; } f;
        if (pread(fd, &f, sizeof f, 0) == (ssize_t)sizeof f && f.magic == GUNFEED_MAGIC && f.seq == f.seq2) {
            if (f.seq != last_seq) { last_seq = f.seq; last_change = t; }
            if (t - last_change < 500 && f.player >= 1 && f.player <= MAX_PADS) {
                int p = f.player - 1;
                if (g_gun_p != p) fprintf(stderr, "[rio2pad] light gun live: player %d (mouse now aims for the last-used gamepad's player)\n", p + 1);
                if ((f.buttons & GF_COIN) && !(g_gun_btn & GF_COIN)) g_gun_coin_t = t;
                if (g_debug && f.buttons != g_gun_btn) fprintf(stderr, "[rio2pad] gun buttons 0x%x\n", f.buttons);
                g_gun_btn = f.buttons;
                g_gun_p = p;
                if ((f.flags & 1) && f.x == f.x && f.y == f.y) {   // (not NaN)
                    float ax = f.x, ay = f.y;   // the picture as shown: map like the mouse (hybrid 4P views)
                    if (RAVEN_VIEW == 1) ax *= 0.5f;
                    else if (RAVEN_VIEW == 4 && GFX_RES_H > 0) {
                        float band = (float)GFX_RES_W * 9.0f / 32.0f / GFX_RES_H;
                        if (band < 1) ay = (ay - (1 - band) / 2) / band;
                    }
                    g_aim[p][0] = ax < 0 ? 0 : ax > 1 ? 1 : ax;
                    g_aim[p][1] = ay < 0 ? 0 : ay > 1 ? 1 : ay;
                }
                return;
            }
        }
        if (t - last_change >= 500) { close(fd); fd = -1; }   // driver gone or restarted: look again in a second
    }
    if (g_gun_p >= 0) fprintf(stderr, "[rio2pad] light gun feed stopped: player %d released, mouse back on player 1\n", g_gun_p + 1);
    g_gun_p = -1;
    g_gun_btn = 0;
}

// Called from the pad thread every ~4 ms: integrate the left stick into the aim point.
static void update_aim(void)
{
    static long long last, last_sh;
    long long t = now_ms();
    float dt = last ? (t - last) / 1000.0f : 0;
    last = t;
    const char *shpath = getenv("RIO2PAD_STATE_FILE");
    if (shpath && *shpath && t - last_sh >= 8) {
        last_sh = t;
        FILE *sf = fopen(shpath, "rb");
        if (sf) {
            struct { uint32_t magic; int32_t active[4]; int32_t btn[4][32]; int32_t axis[4][8]; } st;
            if (fread(&st, sizeof st, 1, sf) == 1 && st.magic == 0x52494F32) {
                for (int p = 0; p < MAX_PADS; p++) if (st.active[p] && g_pads[p].fd == -1) {
                    g_pads[p].fd = -2;   // virtual pad from shared state file
                    snprintf(g_pads[p].path, sizeof g_pads[p].path, "winpad%d", p);
                    fprintf(stderr, "[rio2pad] player %d = Windows XInput Gamepad %d\n", p + 1, p + 1);
                }
                for (int p = 0; p < MAX_PADS; p++) if (g_pads[p].fd == -2) {
                    if (!st.active[p]) { g_pads[p].fd = -1; continue; }
                    if (getenv("RIO2PAD_FREEPLAY") && !atoi(getenv("RIO2PAD_FREEPLAY")) && st.btn[p][PAD_Y] && !g_pads[p].btn[PAD_Y])
                        g_pads[p].coin_t = t;
                    for (int b = 0; b < 32; b++) g_pads[p].btn[b] = st.btn[p][b];
                    for (int a = 0; a < 8; a++) g_pads[p].axis[a] = st.axis[p][a];
                }
            }
            fclose(sf);
        }
    }
    poll_gunfeed();
    for (int p = 0; p < MAX_PADS; p++) {
        if (p == g_gun_p) continue;   // light gun: aim comes from the feed only
        if (g_remote_aim[p][0] >= 0) {   // browser player: aims where their mouse is (or their pad moved it)
            // the browser gets the picture as shown, so map it like the local mouse (hybrid 4P views)
            float ax = g_remote_aim[p][0], ay = g_remote_aim[p][1];
            if (RAVEN_VIEW == 1) ax *= 0.5f;
            else if (RAVEN_VIEW == 4 && GFX_RES_H > 0) {
                float band = (float)GFX_RES_W * 9.0f / 32.0f / GFX_RES_H;
                if (band < 1) ay = (ay - (1 - band) / 2) / band;
            }
            g_aim[p][0] = ax < 0 ? 0 : ax > 1 ? 1 : ax;
            g_aim[p][1] = ay < 0 ? 0 : ay > 1 ? 1 : ay;
            continue;
        }
        if (g_pads_muted && g_pads[p].fd != -3) continue;
        float sx = g_pads[p].axis[3] / 32767.0f, sy = g_pads[p].axis[4] / 32767.0f;   // right stick (or left stick if larger)
        float lx = g_pads[p].axis[0] / 32767.0f, ly = g_pads[p].axis[1] / 32767.0f;
        if (lx * lx + ly * ly > sx * sx + sy * sy) { sx = lx; sy = ly; }
        if (p == mouse_player() && g_mouse_owns) {   // mouse keeps its player's aim (P1) until a stick is pushed
            if (sx * sx + sy * sy < 0.3f * 0.3f) continue;
            g_mouse_owns = 0;
        }
        if (g_aim_mode) {                       // absolute: centre of stick = centre of screen
            g_aim[p][0] = 0.5f + 0.5f * sx;
            g_aim[p][1] = 0.5f + 0.5f * sy;
            continue;
        }
        float dz = 0.15f;                       // deadzone, then a curve for fine aiming
        if (sx > -dz && sx < dz) sx = 0;
        if (sy > -dz && sy < dz) sy = 0;
        float speed = rio2pad_stick_speed;                   // screen widths per second at full tilt
        g_aim[p][0] += sx * (sx < 0 ? -sx : sx) * speed * dt;
        g_aim[p][1] += sy * (sy < 0 ? -sy : sy) * speed * dt;
        for (int k = 0; k < 2; k++) {
            if (g_aim[p][k] < 0) g_aim[p][k] = 0;
            if (g_aim[p][k] > 1) g_aim[p][k] = 1;
        }
    }
}

static void install_hook(void)
{
    // Trampoline: the 14 overwritten bytes are "test %edi,%edi; js rel32; cmp $0x1ff,%edi".
    unsigned char *t = mmap(NULL, 4096, PROT_READ | PROT_WRITE | PROT_EXEC,
                            MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    unsigned char *p = t;
    *p++ = 0x85; *p++ = 0xff;                          // test %edi,%edi
    *p++ = 0x79; *p++ = 14;                            // jns +14 (skip the abs jmp)
    write_abs_jmp(p, SW_GET_JS_TGT); p += 14;          // js taken -> original target
    *p++ = 0x81; *p++ = 0xff; memcpy(p, "\xff\x01\x00\x00", 4); p += 4;   // cmp $0x1ff,%edi
    write_abs_jmp(p, SW_GET_RESUME);                   // flags survive the jmp
    sw_get_orig = (sw_get_fn)t;

    unsigned char *f = (unsigned char *)SW_GET;
    static const unsigned char expect[14] = {0x85,0xff,0x0f,0x88,0xd0,0x05,0x00,0x00,0x81,0xff,0xff,0x01,0x00,0x00};
    if (memcmp(f, expect, 14) != 0) {
        fprintf(stderr, "[rio2pad] unexpected bytes at sw_get, not hooking (different game build?)\n");
        return;
    }
    mprotect((void *)(SW_GET & ~0xfffUL), 0x2000, PROT_READ | PROT_WRITE | PROT_EXEC);
    write_abs_jmp(f, (uint64_t)sw_get_hook);
}

// Cabinet adjustments are read with adj_get(section, key) @0x53f270. "sound"/"gameVolume" is the
// in-game and cutscene volume (attract uses "attractVolume"); on this install it is 0, so gameplay
// and cutscenes were silent while attract played. Report 100 instead of 0 (RIO2PAD_GAMEVOL=n forces n).
#define ADJ_GET 0x53f270UL
typedef int (*adj_get_fn)(const char *, const char *);
static adj_get_fn adj_get_orig;
static int adj_get_hook(const char *sec, const char *key)
{
    int v = adj_get_orig(sec, key);
    // Free play: no coins needed to start (RIO2PAD_FREEPLAY=0 restores the cabinet's setting).
    if (key && !strcmp(key, "freeplay") && !(getenv("RIO2PAD_FREEPLAY") && !atoi(getenv("RIO2PAD_FREEPLAY")))) {
        static int said;
        if (!said++) fprintf(stderr, "[rio2pad] adjustment freeplay = %d -> 1\n", v);
        return 1;
    }
    if (key && strstr(key, "olume")) {
        static char seen[8][32];
        int r = v;
        if (!strcmp(key, "gameVolume")) {
            if (getenv("RIO2PAD_GAMEVOL")) r = atoi(getenv("RIO2PAD_GAMEVOL"));
            else if (v == 0) r = 100;
        }
        for (int i = 0; i < 8; i++) {
            if (!strcmp(seen[i], key)) break;
            if (!seen[i][0]) {
                snprintf(seen[i], sizeof seen[i], "%s", key);
                fprintf(stderr, "[rio2pad] adjustment %s/%s = %d%s\n", sec ? sec : "?", key, v,
                        r != v ? " (overridden)" : "");
                break;
            }
        }
        v = r;
    }
    return v;
}

static void hook_adj_get(void)
{
    static const unsigned char expect[17] = {0x48,0x83,0xec,0x08,0x48,0x89,0xf2,0x31,0xc9,0x48,0x89,0xfe,
                                             0xbf,0xc0,0x3c,0xcc,0x01};
    unsigned char *f = (unsigned char *)ADJ_GET;
    if (memcmp(f, expect, 17)) { fprintf(stderr, "[rio2pad] unexpected bytes at adj_get, not hooking\n"); return; }
    unsigned char *t = mmap(NULL, 4096, PROT_READ | PROT_WRITE | PROT_EXEC, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (t == MAP_FAILED) return;
    memcpy(t, f, 17);                      // all position-independent
    write_abs_jmp(t + 17, ADJ_GET + 17);   // resume at the call @0x53f281
    adj_get_orig = (adj_get_fn)t;
    // Free play: blank the "Money In $n" amount (saved coins from testing). MoneyInCallback
    // @0x447bc0 (buf in rsi) becomes: movb $0,(%rsi); ret.
    if (!(getenv("RIO2PAD_FREEPLAY") && !atoi(getenv("RIO2PAD_FREEPLAY")))) {
        unsigned char *m = (unsigned char *)0x447bc0UL;
        mprotect((void *)(0x447bc0UL & ~0xfffUL), 0x1000, PROT_READ | PROT_WRITE | PROT_EXEC);
        if (!memcmp(m, "\x41\x55\x41\x54\x49\x89\xfd", 7)) memcpy(m, "\xc6\x06\x00\xc3", 4);
        else fprintf(stderr, "[rio2pad] unexpected bytes at MoneyInCallback, left alone\n");
    }
    mprotect((void *)(ADJ_GET & ~0xfffUL), 0x2000, PROT_READ | PROT_WRITE | PROT_EXEC);
    write_abs_jmp(f, (uint64_t)adj_get_hook);
}

// Open any newly plugged-in, non-mouse joystick into the first free player slot.
// RIO2PAD_PADSTART=2 (F1 Input "Gamepads start at"): pads begin at player 2, so mouse + keyboard play
// player 1 alone. Not in online coop, where this PC's player is its first pad / mouse / keyboard.
static int pad_first(void)
{
    static int f = -1;
    if (f < 0) {
        const char *s = getenv("RIO2PAD_PADSTART"), *c = getenv("RAVEN_COOP");
        f = s && atoi(s) == 2 && !(c && *c) ? 1 : 0;
        if (f) fprintf(stderr, "[rio2pad] gamepads start at player 2 (mouse + keyboard = player 1)\n");
    }
    return f;
}
static void scan_pads(void)
{
    const char *dirs[2] = {"/dev/input", getenv("RIO2PAD_JSDIR")};
    for (int d = 0; d < 2; d++) {
        if (!dirs[d] || !*dirs[d]) continue;
        for (int n = 0; n < 16; n++) {
            char path[64], name[128] = "Gamepad";
            snprintf(path, sizeof path, "%s/js%d", dirs[d], n);
            int taken = 0, slot = -1;
            for (int p = 0; p < MAX_PADS; p++) {
                if (g_pads[p].fd >= 0 && !strcmp(g_pads[p].path, path)) taken = 1;
                if (g_pads[p].fd == -1 && slot < 0 && p >= pad_first()) slot = p;
            }
            if (taken || slot < 0) continue;
            int fd = open(path, O_RDONLY | O_NONBLOCK);
            if (fd < 0) continue;
            ioctl(fd, JSIOCGNAME(sizeof name), name);
            if (strcasestr(name, "mouse")) { close(fd); continue; }
            // gyro/accelerometer nodes of a pad (e.g. "Steam Controller Motion Sensors") are not pads
            if (strcasestr(name, "motion sensors") || strcasestr(name, "accelerometer")) { close(fd); continue; }
            memset((void *)g_pads[slot].btn, 0, sizeof g_pads[slot].btn);
            memset((void *)g_pads[slot].axis, 0, sizeof g_pads[slot].axis);
            snprintf(g_pads[slot].path, sizeof g_pads[slot].path, "%s", path);
            g_pads[slot].used = 0;
            // DualShock 4 / DualSense: "Sony ... Wireless Controller", "DualSense Wireless Controller"
            g_pads[slot].sony = strcasestr(name, "sony") || strcasestr(name, "dualsense") || strcasestr(name, "dualshock") ||
                                (strcasestr(name, "wireless controller") && !strcasestr(name, "xbox"));
            g_pads[slot].fd = fd;
            fprintf(stderr, "[rio2pad] player %d = %s (%s)\n", slot + 1, path, name);
        }
    }
}

// ---- mouse, through our own X11 connection (libX11 loaded at run time) ----
typedef unsigned long XID_;
static struct {
    void *dpy;
    void *(*open)(const char *);
    int (*focus)(void *, XID_ *, int *);
    int (*query)(void *, XID_, XID_ *, XID_ *, int *, int *, int *, int *, unsigned *);
    int (*geom)(void *, XID_, XID_ *, int *, int *, unsigned *, unsigned *, unsigned *, unsigned *);
    int (*warp)(void *, XID_, XID_, int, int, unsigned, unsigned, int, int);
    int (*flush)(void *);
    XID_ (*atom)(void *, const char *, int);
    int (*prop)(void *, XID_, XID_, long, long, int, XID_, XID_ *, int *, unsigned long *, unsigned long *, unsigned char **);
    int (*xfree)(void *);
    int (*tree)(void *, XID_, XID_ *, XID_ *, XID_ **, unsigned *);
    int (*keymap)(void *, char *);
    unsigned char (*k2c)(void *, XID_);
} X;

static int x_init(void)
{
    static int tried;
    if (X.dpy || tried) return X.dpy != NULL;
    tried = 1;
    void *h = dlopen("libX11.so.6", RTLD_NOW | RTLD_LOCAL);
    if (!h) { fprintf(stderr, "[rio2pad] mouse: no libX11, mouse off\n"); return 0; }
    X.open = dlsym(h, "XOpenDisplay");          X.focus = dlsym(h, "XGetInputFocus");
    X.query = dlsym(h, "XQueryPointer");        X.geom = dlsym(h, "XGetGeometry");
    X.warp = dlsym(h, "XWarpPointer");          X.flush = dlsym(h, "XFlush");
    X.atom = dlsym(h, "XInternAtom");           X.prop = dlsym(h, "XGetWindowProperty");
    X.xfree = dlsym(h, "XFree");                X.tree = dlsym(h, "XQueryTree");
    X.keymap = dlsym(h, "XQueryKeymap");        X.k2c = dlsym(h, "XKeysymToKeycode");
    if (!X.open || !X.focus || !X.query || !X.geom || !X.warp || !X.flush || !X.atom || !X.prop || !X.xfree || !X.tree) return 0;
    X.dpy = X.open(NULL);
    fprintf(stderr, "[rio2pad] mouse: %s\n", X.dpy ? "X11 connected" : "XOpenDisplay failed, mouse off");
    return X.dpy != NULL;
}

// Is window w (or one of its parents) a window of this process? (_NET_WM_PID; cached for the last window)
static int x_ours(XID_ w)
{
    static XID_ last; static int last_ok;
    // A newly mapped window may not yet have its _NET_WM_PID property.
    // Retry a negative lookup so startup timing cannot permanently disable input.
    if (w == last && last_ok) return 1;
    last = w; last_ok = 0;
    XID_ pid_atom = X.atom(X.dpy, "_NET_WM_PID", 0), cur = w;
    for (int depth = 0; cur && depth < 8; depth++) {
        XID_ type, root, parent, *kids = NULL; int fmt; unsigned long n, after; unsigned char *data = NULL; unsigned nk;
        if (X.prop(X.dpy, cur, pid_atom, 0, 1, 0, 0 /*AnyPropertyType*/, &type, &fmt, &n, &after, &data) == 0 && data) {
            if (n == 1 && fmt == 32) last_ok = (pid_t)*(unsigned long *)data == getpid();
            X.xfree(data);
            if (n == 1) return last_ok;
        }
        if (!X.tree(X.dpy, cur, &root, &parent, &kids, &nk)) break;
        if (kids) X.xfree(kids);
        if (parent == root) break;
        cur = parent;
    }
    return last_ok;
}

static int our_window_focused(void)
{
    if (!x_init()) return 0;
    XID_ w; int rev;
    X.focus(X.dpy, &w, &rev);
    return w > 1 && x_ours(w);
}

static void poll_mouse(void)
{
    static int have_last, lx, ly;
    g_mouse_btn[0] = g_mouse_btn[1] = g_mouse_btn[2] = 0;
    static int (*ui_is_open)(void); static int ui_looked;
    if (!ui_looked) { ui_looked = 1; ui_is_open = (int (*)(void))dlsym(RTLD_DEFAULT, "ravenui_is_open"); }
    if (!rio2pad_mouse_mode || !x_init() || (ui_is_open && ui_is_open())) { have_last = 0; return; }
    XID_ w; int rev;
    X.focus(X.dpy, &w, &rev);
    if (w <= 1 /*None, PointerRoot*/ || !x_ours(w)) { have_last = 0; return; }
    int mp = mouse_player();   // player 1, or with a light gun live the last-used gamepad's player
    static int last_mp;
    if (mp != last_mp) { last_mp = mp; g_mouse_owns = 0; have_last = 0; }
    XID_ root, child; int rx, ry, wx, wy, gx, gy; unsigned mask, ww, wh, bw, dep;
    if (!X.geom(X.dpy, w, &root, &gx, &gy, &ww, &wh, &bw, &dep) || !ww || !wh) return;
    if (!X.query(X.dpy, w, &root, &child, &rx, &ry, &wx, &wy, &mask)) { have_last = 0; return; }   // other screen
    int inside = wx >= 0 && wy >= 0 && wx < (int)ww && wy < (int)wh;
    if (rio2pad_mouse_mode == 1) {
        if (have_last && (wx != lx || wy != ly) && inside) {
            g_mouse_owns = 1;
            // map against the picture as shown (ravengfx.c centres it with bars when the window is larger)
            static int *pic; if (!pic) pic = dlsym(RTLD_DEFAULT, "ravengfx_pic");
            float ax = (wx + 0.5f) / ww, ay = (wy + 0.5f) / wh;
            if (pic && pic[2] > 0 && pic[3] > 0) { ax = (wx - pic[0] + 0.5f) / pic[2]; ay = (wy - pic[1] + 0.5f) / pic[3]; }
            // hybrid 4-player views (ravengfx.c raven_view): menu shows the left half only;
            // mission draws the 2D layer (crosshairs) in the middle 32:9 band
            if (RAVEN_VIEW == 1) ax *= 0.5f;
            else if (RAVEN_VIEW == 4 && GFX_RES_H > 0) {
                float band = (float)GFX_RES_W * 9.0f / 32.0f / GFX_RES_H;
                if (band < 1) ay = (ay - (1 - band) / 2) / band;
            }
            g_aim[mp][0] = ax < 0 ? 0 : ax > 1 ? 1 : ax;
            g_aim[mp][1] = ay < 0 ? 0 : ay > 1 ? 1 : ay;
        }
        lx = wx; ly = wy; have_last = 1;
    } else {
        int mx = ww / 2, my = wh / 2;
        if (have_last && (wx != mx || wy != my)) {
            g_mouse_owns = 1;
            g_aim[mp][0] += (float)(wx - mx) / ww * rio2pad_mouse_sens;
            g_aim[mp][1] += (float)(wy - my) / wh * rio2pad_mouse_sens;
            for (int k = 0; k < 2; k++) {
                if (g_aim[mp][k] < 0) g_aim[mp][k] = 0;
                if (g_aim[mp][k] > 1) g_aim[mp][k] = 1;
            }
        }
        X.warp(X.dpy, 0, w, 0, 0, 0, 0, mx, my);
        X.flush(X.dpy);
        have_last = 1; inside = 1;
    }
    if (inside) {
        g_mouse_btn[0] = !!(mask & (1u << 8));    // Button1Mask
        g_mouse_btn[1] = !!(mask & (1u << 9));    // Button2Mask (middle)
        g_mouse_btn[2] = !!(mask & (1u << 10));   // Button3Mask (right)
    }
}

// Keyboard state through the same X11 connection (only when the focused window is the game's).
static void poll_keys(void)
{
    static int (*ui_is_open)(void); static int ui_looked;
    if (!ui_looked) { ui_looked = 1; ui_is_open = (int (*)(void))dlsym(RTLD_DEFAULT, "ravenui_is_open"); }
    if (!x_init() || !X.keymap || !X.k2c || (ui_is_open && ui_is_open())) { g_kb = 0; return; }
    XID_ w; int rev;
    X.focus(X.dpy, &w, &rev);
    if (w <= 1 || !x_ours(w)) { g_kb = 0; return; }
    static const struct { XID_ sym; int bit; } map[] = {
        {0xff0d, KB_START1}, {0xff8d, KB_START1}, {'1', KB_START1}, {'2', KB_START2}, {0xffbf, KB_TEST},
        {' ', KB_FIRE}, {'r', KB_RELOAD}, {'g', KB_GRENADE},
        {0xff51, KB_LEFT}, {0xff53, KB_RIGHT}, {0xff52, KB_UP}, {0xff54, KB_DOWN},
    };
    static unsigned char code[sizeof map / sizeof *map];
    static int coded;
    if (!coded) { coded = 1; for (unsigned i = 0; i < sizeof map / sizeof *map; i++) code[i] = X.k2c(X.dpy, map[i].sym); }
    char km[32];
    X.keymap(X.dpy, km);
    int kb = 0;
    for (unsigned i = 0; i < sizeof map / sizeof *map; i++)
        if (code[i] && (km[code[i] >> 3] & (1 << (code[i] & 7)))) kb |= map[i].bit;
    static int prev;
    if (kb != prev && getenv("RIO2PAD_DEBUG")) fprintf(stderr, "[rio2pad] keys 0x%x\n", kb);
    prev = kb;
    g_kb = kb;
    // arrows move P1's aim (about one screen width per second)
    static long long last;
    long long t = now_ms(); float dt = last ? (t - last) / 1000.0f : 0; last = t;
    if (dt > 0.1f) dt = 0.1f;
    if ((kb & (KB_LEFT | KB_RIGHT | KB_UP | KB_DOWN)) && g_gun_p != 0) {
        if (mouse_player() == 0) g_mouse_owns = 1;
        if (kb & KB_LEFT) g_aim[0][0] -= dt;
        if (kb & KB_RIGHT) g_aim[0][0] += dt;
        if (kb & KB_UP) g_aim[0][1] -= dt;
        if (kb & KB_DOWN) g_aim[0][1] += dt;
        for (int k = 0; k < 2; k++) { if (g_aim[0][k] < 0) g_aim[0][k] = 0; if (g_aim[0][k] > 1) g_aim[0][k] = 1; }
    }
}

static void dump_swlog(void)
{
    FILE *f = fopen(g_swlog, "w");
    if (!f) return;
    for (int i = 0; i < MAX_SW; i++)
        if (g_swcount[i]) fprintf(f, "%d %u\n", i, g_swcount[i]);
    fprintf(f, "start %d %d %d %d test %d %d %d\n", G_START_IDS[0], G_START_IDS[1], G_START_IDS[2],
            G_START_IDS[3], G_TEST_IDS[0], G_TEST_IDS[1], G_TEST_IDS[2]);
    fclose(f);
}

// Light gun live: the gun has player 1 and pads start at player 2, but with a Steam Deck docked its own
// controls are pad 1 (player 2) and an extra controller only gets player 3, which a 2-player cabinet lacks.
// So a pad that is used takes the lowest player slot whose pad has never been used (or is empty).
static void claim_slots(void)
{
    if (g_gun_p < 0) return;
    for (int p = MAX_PADS - 1; p > 0; p--) {
        if (g_pads[p].fd < 0 || !g_pads[p].used) continue;
        for (int q = pad_first(); q < p; q++) {
            if (q == g_gun_p || (g_pads[q].fd >= 0 && g_pads[q].used) || g_pads[q].fd < -1) continue;
            struct pad t = g_pads[q]; g_pads[q] = g_pads[p]; g_pads[p] = t;
            fprintf(stderr, "[rio2pad] light gun: %s (used) is now player %d; %s player %d\n", g_pads[q].path, q + 1,
                    g_pads[p].fd >= 0 ? g_pads[p].path : "empty slot", p + 1);
            if (g_pad_last == p) g_pad_last = q;
            break;
        }
    }
}

static void *pad_thread(void *arg)
{
    (void)arg;
    time_t last_scan = 0, last_log = time(NULL);
    for (;;) {
        time_t now = time(NULL);
        if (now != last_scan) { scan_pads(); last_scan = now; }
        if (g_swlog && now - last_log >= 5) { dump_swlog(); last_log = now; }
        if (g_players4 && !g_coop_mode) map_append_4p();   // coop: at the frame tick (same frame on every PC)
        static time_t last_proc;
        if (getenv("RIO2PAD_PROCLOG") && now - last_proc >= 2) {   // live game procs = current screen/state
            static char prev[2048];
            char cur[2048] = "";
            last_proc = now;
            for (int i = 0; i < 64; i++) {
                const char *slot = (const char *)(0x1dd78c0UL + i * 0x448UL);
                if ((slot[0x28] & 1) && slot[0] && strlen(cur) + 42 < sizeof cur) {
                    strncat(cur, " ", sizeof cur - strlen(cur) - 1);
                    strncat(cur, slot, 0x28);
                }
            }
            if (strcmp(cur, prev)) { fprintf(stderr, "[rio2pad] t=%ld procs:%s\n", (long)(now - g_t_start), cur); strcpy(prev, cur); }
        }

        struct pollfd pfd[MAX_PADS];
        int np = 0, map[MAX_PADS];
        for (int p = 0; p < MAX_PADS; p++)
            if (g_pads[p].fd >= 0) { pfd[np].fd = g_pads[p].fd; pfd[np].events = POLLIN; map[np++] = p; }
        poll_mouse();
        poll_keys();
        poll_browser();
        { static time_t la; if (now != la) { la = now; streamweb_hook_alsa(); } }
        update_aim();
        if (poll(pfd, np, 4) <= 0) continue;

        for (int i = 0; i < np; i++) {
            struct pad *pd = &g_pads[map[i]];
            if (pfd[i].revents & (POLLERR | POLLHUP | POLLNVAL)) {
                fprintf(stderr, "[rio2pad] player %d disconnected\n", map[i] + 1);
                close(pd->fd); pd->fd = -1;       // wireless pad slept/unplugged: slot frees, rescan
                continue;
            }
            struct js_event e;
            while (read(pd->fd, &e, sizeof e) == sizeof e) {
                int type = e.type & ~JS_EVENT_INIT;
                // PlayStation pads: cross 0, circle 1, triangle 2, square 3, L1 4, R1 5, L2 6, R2 7,
                // share/create 8, options 9 -> the Xbox numbers used here (L2/R2 also come as axes 2/5)
                if (type == JS_EVENT_BUTTON && pd->sony) {
                    static const signed char ps2x[16] = {PAD_A, PAD_B, PAD_Y, PAD_X, PAD_LB, PAD_RB, -1, -1, PAD_BACK, PAD_START, -1, -1, -1, -1, -1, -1};
                    int b = e.number < 16 ? ps2x[e.number] : -1;
                    if (b < 0) continue;
                    e.number = (unsigned char)b;
                }
                if (type == JS_EVENT_BUTTON && e.number < 32) {
                    if (getenv("RIO2PAD_FREEPLAY") && !atoi(getenv("RIO2PAD_FREEPLAY")) && e.number == PAD_Y && e.value && !pd->btn[PAD_Y] && !(e.type & JS_EVENT_INIT))
                        pd->coin_t = now_ms();
                    pd->btn[e.number] = e.value;
                    if (e.value && !(e.type & JS_EVENT_INIT)) { g_pad_last = map[i]; pd->used = 1; }
                    if (g_debug) fprintf(stderr, "[rio2pad] P%d button %d = %d\n", map[i] + 1, e.number, e.value);
                } else if (type == JS_EVENT_AXIS && e.number < 8) {
                    pd->axis[e.number] = e.value;
                    if ((e.number == 2 || e.number == 5) && e.value > 0 && !(e.type & JS_EVENT_INIT)) { g_pad_last = map[i]; pd->used = 1; }
                }
            }
        }
        claim_slots();
    }
    return NULL;
}

// On shutdown/restart the game joins worker threads it may never have started (handle 0).
// Old glibc tolerated that; current glibc dereferences it and segfaults.
int pthread_timedjoin_np(pthread_t th, void **ret, const struct timespec *abstime)
{
    static int (*real)(pthread_t, void **, const struct timespec *);
    if (!th) return ESRCH;
    if (!real) real = dlsym(RTLD_NEXT, "pthread_timedjoin_np");
    return real(th, ret, abstime);
}

int pthread_join(pthread_t th, void **ret)
{
    static int (*real)(pthread_t, void **);
    if (!th) return ESRCH;
    if (!real) real = dlsym(RTLD_NEXT, "pthread_join");
    return real(th, ret);
}

// thread_join_ms(&handle, ms) wrapper: skip the join when the worker was never started.
static void safe_join_ms(pthread_t *h, int ms)
{
    if (!h || !*h) return;
    ((void (*)(pthread_t *, int))THREAD_JOIN_MS)(h, ms);
}

static void patch_shutdown_join(void)
{
    unsigned char *call = (unsigned char *)SHUTDOWN_JOIN_CALL;
    if (call[0] != 0xe8 || (uintptr_t)(call + 5) + *(int32_t *)(call + 1) != THREAD_JOIN_MS) {
        fprintf(stderr, "[rio2pad] unexpected shutdown join call, not patching\n");
        return;
    }
    // rel32 must reach the stub, so place it in low memory near the game image.
    unsigned char *stub = mmap((void *)0x30000000UL, 4096, PROT_READ | PROT_WRITE | PROT_EXEC,
                               MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    if (stub == MAP_FAILED) { fprintf(stderr, "[rio2pad] no stub memory, not patching\n"); return; }
    write_abs_jmp(stub, (uint64_t)safe_join_ms);
    mprotect((void *)(SHUTDOWN_JOIN_CALL & ~0xfffUL), 0x2000, PROT_READ | PROT_WRITE | PROT_EXEC);
    *(int32_t *)(call + 1) = (int32_t)((uintptr_t)stub - (uintptr_t)(call + 5));
}

// The protection wrapper dlclose()s library handles that are no longer valid on current glibc,
// which crashes inside ld.so. Make its dlclose a no-op (the handles just stay loaded).
static void patch_envelope_dlclose(void)
{
    unsigned char *f = (unsigned char *)ENVELOPE_DLCLOSE;
    if (f[0] != 0xff || f[1] != 0x25) {
        fprintf(stderr, "[rio2pad] unexpected dlclose stub, not patching\n");
        return;
    }
    mprotect((void *)(ENVELOPE_DLCLOSE & ~0xfffUL), 0x1000, PROT_READ | PROT_WRITE | PROT_EXEC);
    memcpy(f, "\x31\xc0\xc3", 3);   // xor %eax,%eax; ret
}

// irt_systemSetCabinetType() starts with "lea -0x7(%rdi),%eax" to index a 5-entry jump table
// (types 7..11). The I/O layer passes 0 here, which leaves the gun count at 0. Replacing the lea
// with "xor %eax,%eax; nop" always takes the type-7 case: 2 guns.
// RIO2PAD_SKIPBOOT=1 (testing): never start the boot-time File Test or Gun Calibration procs.
// Each site is "call proc_start(name, 0)" @0x5aa0b0; the code after it waits while the proc runs,
// so with the call removed the wait ends at once and boot continues to attract.
static void patch_skip_boot_checks(void)
{
    static const uintptr_t sites[] = {
        // filetest_proc (0x49e8c6) is left running: its menu shows anyway, and START skips it.
        0x417edd,   // proc_start("GunCalProc")
        0x417f08,   // proc_start("GunCalProc"), second path
    };
    for (unsigned i = 0; i < sizeof sites / sizeof *sites; i++) {
        unsigned char *c = (unsigned char *)sites[i];
        mprotect((void *)(sites[i] & ~0xfffUL), 0x2000, PROT_READ | PROT_WRITE | PROT_EXEC);
        if (c[0] != 0xe8 || sites[i] + 5 + *(int32_t *)(c + 1) != 0x5aa0b0UL) {
            fprintf(stderr, "[rio2pad] skipboot: unexpected code at %#lx, left alone\n", (unsigned long)sites[i]);
            continue;
        }
        memset(c, 0x90, 5);
    }
    // Boot also calls guns_need_cal() @0x417aa0, which calibrates each gun inline (0x4168f0) when its
    // saved "gun%iCalibration" is missing. Make it return 0 ("all calibrated").
    unsigned char *nc = (unsigned char *)0x417aa0UL;
    mprotect((void *)(0x417aa0UL & ~0xfffUL), 0x1000, PROT_READ | PROT_WRITE | PROT_EXEC);
    if (!memcmp(nc, "\x53\x48\x83\xec\x50", 5)) memcpy(nc, "\x31\xc0\xc3", 3);   // xor eax,eax; ret
    else fprintf(stderr, "[rio2pad] skipboot: unexpected code at 0x417aa0, left alone\n");
    fprintf(stderr, "[rio2pad] skipboot: file test and gun calibration disabled\n");
}

static void make_writable(uintptr_t a, size_t n)
{
    uintptr_t lo = a & ~0xfffUL, hi = (a + n + 0xfff) & ~0xfffUL;
    mprotect((void *)lo, hi - lo, PROT_READ | PROT_WRITE | PROT_EXEC);
}

// Replace n bytes at a (if they are `expect`) with `with` (m bytes, rest NOPs). Logs what it did.
static int patch(uintptr_t a, const char *expect, const char *with, int n, int m, const char *what)
{
    if (memcmp((void *)a, expect, n)) { fprintf(stderr, "[rio2pad] unexpected bytes at %s, left alone\n", what); return 0; }
    make_writable(a, n);
    memset((void *)a, 0x90, n);
    memcpy((void *)a, with, m);
    fprintf(stderr, "[rio2pad] 4-player cabinet: %s patched\n", what);
    return 1;
}

static void patch_gun_count(void)
{
    unsigned char *f = (unsigned char *)IRT_SET_CABTYPE;
    if (memcmp(f, "\x8d\x47\xf9", 3) != 0) {
        fprintf(stderr, "[rio2pad] unexpected irt cabinet-type code, not patching\n");
        return;
    }
    // jump table for irt types 7..11: index 0 = 2 guns, index 3 = 4 guns (gun count 0x1f392d0,
    // which the per-frame gun poll 0x624110 loops over)
    int guns = getenv("RIO2PAD_GUNS") ? atoi(getenv("RIO2PAD_GUNS")) : g_players4 ? 4 : 2;
    make_writable(IRT_SET_CABTYPE, 3);
    memcpy(f, guns >= 3 ? "\x6a\x03\x58" : "\x31\xc0\x90", 3);   // push 3; pop rax  /  xor eax,eax
    if (!g_players4) return;

    // Everything below: the 4-player cabinet (type 9), found on Windows (win/rio2pad_win.c patch_misc,
    // github_staging/NEXT_STEPS_COOP.md "type 9" sections).
    // The game never calls irt_systemSetCabinetType itself here, and the gun device (poll 0x624110) is
    // switched off for good when its first poll finds 0 guns. So set the gun count now.
    IRT_SET_CABTYPE_FN(10);
    // I/O device list (0x436400): cabinet types 3 and 8 include the gun device (mask bit 8); the
    // 4-player cabinet has other gun hardware (bit 0x800) and leaves it out. Add bit 8 to every mask.
    static const uintptr_t imm[] = {0x43642f, 0x436435, 0x43643b, 0x436440, 0x436445, 0x43644a, 0x43644f, 0x436454};
    int n = 0;
    for (unsigned i = 0; i < 8; i++) {
        unsigned char *b = (unsigned char *)imm[i];
        if ((b[0] & ~4) == 0 && (b[1] == 8 || b[1] == 9)) { make_writable(imm[i], 1); b[0] |= 8; n++; }
    }
    fprintf(stderr, "[rio2pad] 4-player cabinet: gun device added to %d/8 device masks\n", n);
    // The game counts RIO2 I/O boards and stops at "Number of RIO2 boards detected ... Press TEST".
    if (!getenv("RIO2PAD_BOARDSKIP") || atoi(getenv("RIO2PAD_BOARDSKIP")))
        patch(0x4adbc8, "\x0f\x85\xa1\x00\x00\x00", "", 6, 0, "RIO2 board count check");
    // IR-gun input map is only built with "-random": force that branch (je 0x41c060 -> nops)
    patch(0x41bb1c, "\x0f\x84\x3e\x05\x00\x00", "", 6, 0, "IR-gun input map branch");
    // ... which writes through the analog input array pointer that only the stick-gun init sets
    *(unsigned char **)0x180ae78UL = (unsigned char *)0x181c320UL;
    // 4-gun IR map loop sits behind a 4-cashbox operator setting check: force it
    patch(0x41c6ef, "\x0f\x84\xab\x04\x00\x00", "", 6, 0, "4-gun IR map loop (cashbox check)");
    // QR-scanner webcams: one per station on the real cabinet. Without them the attract never lets
    // anyone join. Make the three condition setters see every scanner as present and configured.
    patch(0x44b7b2, "\x0f\x84\xc8\x01\x00\x00", "", 6, 0, "WEBCAMS_NOT_READY (QR gate 1/3)");
    patch(0x4491d1, "\x0f\x85\xa1\xfc\xff\xff", "\xe9\xa2\xfc\xff\xff", 6, 5, "ATTRACT_WEBCAM_CONFIG (QR gate 2/3)");
    patch(0x449039, "\x0f\x85\x49\xfe\xff\xff", "\xe9\x4a\xfe\xff\xff", 6, 5, "P%u_WEBCAM (QR gate 3/3)");
}

// The game's input map (dispatcher table, count 0x1771850, built at boot by 0x41baf0) still misses
// the IR-gun channel bindings and the START joins on this cabinet. Append them once the game's own
// build has finished, so the dispatcher picks them up on the next frame. (Windows: coop_map_append.)
static void map_append_4p(void)
{
    typedef int (*map_fn)(int, int);
    typedef void (*flag_fn)(int, int);
    typedef void (*chan_fn)(int, float, float);
    static int done;
    if (done || *(volatile int *)0x1771850UL < 40) return;
    done = 1;
    int n0 = *(volatile int *)0x1771850UL;
    map_fn map = (map_fn)0x4acdb0UL;
    chan_fn chan = (chan_fn)0x61d240UL;
    chan(580, 0.0f, 1.0f); chan(582, 0.0f, 1.0f); chan(612, 0.0f, 1.0f); chan(614, 0.0f, 1.0f);
    for (int g = 0; g < 4; g++) {
        for (int k = 0; k < 5; k++) map(0x319 + g * 5 + k, 0x206 + g * 12 + k);
        for (int k = 0; k < 3; k++) map(0x319 + g * 5 + k, 0x2a3 + g * 3 + k);
        for (int k = 0; k < 3; k++) ((flag_fn)0x61dee0UL)(0x31b + g * 5 + k, 1);
    }
    // START switches that exist here (577/578/609/610) -> join inputs 718..721 and player START 0x24e..
    map(577, 718); map(578, 719); map(609, 720); map(610, 721);
    map(577, 0x24e); map(578, 0x24f); map(609, 0x250); map(610, 0x251);
    fprintf(stderr, "[rio2pad] 4-player cabinet: 32 IR-gun mappings + START joins appended (game map had %d)\n", n0);
}

// The game's picture size is its -fWxH argument. Adjusted here, before main() reads it (glibc hands
// constructors the real argv), as win/ravengfx_win.c ravengfx_args does on Windows:
//  - 4-player cabinet with RAVEN_WIDE4=1: both cabinet screens side by side, a 32:9 picture;
//  - online coop joiner: the host's picture shape (coopnet_preconnect), as large as fits, since the
//    camera (and every aim ray) follows it and PCs with different shapes desync.
static void picture_size(int argc, char **argv)
{
    static char arg[32];
    int k = -1, w = 0, h = 0;
    for (int i = 1; i < argc; i++) if (!strncmp(argv[i], "-f", 2) && sscanf(argv[i] + 2, "%dx%d", &w, &h) == 2) k = i;
    if (k < 0 || w <= 0 || h <= 0) return;
    int ow = w, oh = h;
    const char *w4 = getenv("RAVEN_WIDE4");
    if (g_players4 && w4 && !strcmp(w4, "1") && w * 9 < h * 32) h = w * 9 / 32 & ~1;
    const char *ca = getenv("RAVEN_COOP_ASPECT");
    int aw, ah;
    if (ca && sscanf(ca, "%d:%d", &aw, &ah) == 2 && aw > 0 && ah > 0 && (long long)w * ah != (long long)h * aw) {
        // exactly the host's shape (a rounded 1066x600 for 16:9 was enough to desync): whole
        // multiples of the reduced ratio, as large as fits
        int a = aw, b = ah; while (b) { int t = a % b; a = b; b = t; }
        int rw = aw / a, rh = ah / a, k = w / rw < h / rh ? w / rw : h / rh;
        if (k > 0) { w = rw * k; h = rh * k; }
        fprintf(stderr, "[ravengfx] coop: picture %dx%d, the host's shape %d:%d\n", w, h, aw, ah);
    }
    if (w == ow && h == oh) return;
    snprintf(arg, sizeof arg, "-f%dx%d", w, h);
    argv[k] = arg;
    fprintf(stderr, "[rio2pad] game picture %dx%d -> %dx%d\n", ow, oh, w, h);
}

__attribute__((constructor)) static void rio2pad_init(int argc, char **argv)
{
    // Only act inside the game itself, not in helper processes it may spawn.
    char exe[256] = "";
    ssize_t n = readlink("/proc/self/exe", exe, sizeof exe - 1);
    if (n <= 0 || !strstr(exe, "/game")) return;
    g_t_start = time(NULL);
    g_debug = getenv("RIO2PAD_DEBUG") != NULL;
    g_autostart = getenv("RIO2PAD_AUTOSTART") != NULL;
    g_swlog = getenv("RIO2PAD_SWLOG");
    if (getenv("RIO2PAD_INPUTLOG")) g_inputlog = fopen(getenv("RIO2PAD_INPUTLOG"), "a");
    if (getenv("RIO2PAD_PROBE")) g_probe = atoi(getenv("RIO2PAD_PROBE"));
    if (getenv("RIO2PAD_DUMPREC")) g_dumprec = atoi(getenv("RIO2PAD_DUMPREC"));
    if (getenv("RIO2PAD_PROBESTEP")) g_probe_step = atoi(getenv("RIO2PAD_PROBESTEP"));
    if (getenv("RIO2PAD_PROBELIST")) {
        char *s = strdup(getenv("RIO2PAD_PROBELIST")), *tok;
        g_probe_t0 = time(NULL) + strtol(s, &tok, 10);
        while (*tok && g_probe_n < 64) g_probe_list[g_probe_n++] = strtol(tok + 1, &tok, 10);
    }
    if (getenv("RIO2PAD_COIN"))
        sscanf(getenv("RIO2PAD_COIN"), "%d,%d,%d,%d", &g_coin_ids[0], &g_coin_ids[1], &g_coin_ids[2], &g_coin_ids[3]);
    // Cabinet type decides which I/O modules start; 3 (4P) and 8 (2P) enable the IR gun module (bit 0x8).
    // The game reads the cached value first, so seeding it overrides the stored setting.
    // RIO2PAD_PLAYERS=4: the 4-player cabinet (type 9, 4 guns). Default 2 (type 8). An online host with
    // 3-4 PCs needs it too. A coop joiner takes the host's setting (coopnet_preconnect).
    coopnet_preconnect();
    const char *coop = getenv("RAVEN_COOP");
    g_players4 = (getenv("RIO2PAD_PLAYERS") && atoi(getenv("RIO2PAD_PLAYERS")) >= 3) ||
                 (coop && !strcmp(coop, "host") && getenv("RAVEN_COOP_PLAYERS") && atoi(getenv("RAVEN_COOP_PLAYERS")) >= 3);
    *G_CABINET_TYPE = getenv("RIO2PAD_CABTYPE") ? atoi(getenv("RIO2PAD_CABTYPE")) : g_players4 ? 9 : 8;
    if (g_players4) fprintf(stderr, "[rio2pad] 4-player cabinet (type %d)\n", *G_CABINET_TYPE);
    picture_size(argc, argv);
    coop_open();
    { extern void coop_install(void); coop_install(); }
    { extern void coopnet_shutdown(void); atexit(coopnet_shutdown); }
    install_hook();
    hook_adj_get();
    patch_shutdown_join();
    patch_envelope_dlclose();
    patch_gun_count();
    {   // Hide the attract "Factory Setup Has Not Been Completed!" banner: attract @0x448e4f does
        // `je banner` when factory_setup_done() @0x444a80 is 0. NOP that jump (RIO2PAD_FACTORYBANNER=1 keeps it).
        unsigned char *j = (unsigned char *)0x448e4fUL;
        if (!getenv("RIO2PAD_FACTORYBANNER")) {
            mprotect((void *)(0x448e4fUL & ~0xfffUL), 0x2000, PROT_READ | PROT_WRITE | PROT_EXEC);
            if (!memcmp(j, "\x0f\x84\x4b\x03\x00\x00", 6)) memset(j, 0x90, 6);
            else fprintf(stderr, "[rio2pad] unexpected bytes at factory banner check, left alone\n");
        }
    }
    if (getenv("RIO2PAD_SKIPBOOT") && atoi(getenv("RIO2PAD_SKIPBOOT"))) { g_skipboot = 1; patch_skip_boot_checks(); }
    for (int p = 0; p < MAX_PADS; p++) g_aim[p][0] = g_aim[p][1] = 0.5f;
    if (getenv("RIO2PAD_STICKSPEED")) rio2pad_stick_speed = strtof(getenv("RIO2PAD_STICKSPEED"), NULL);
    g_aim_mode = getenv("RIO2PAD_AIM") && !strcmp(getenv("RIO2PAD_AIM"), "abs");
    if (getenv("RIO2PAD_MOUSE")) {
        const char *m = getenv("RIO2PAD_MOUSE");
        rio2pad_mouse_mode = !strcmp(m, "relative") ? 2 : (!strcmp(m, "0") || !strcmp(m, "off")) ? 0 : 1;
    }
    if (getenv("RIO2PAD_MOUSESENS")) rio2pad_mouse_sens = strtof(getenv("RIO2PAD_MOUSESENS"), NULL);
    mprotect((void *)(IRT_GUN_CONNECTED & ~0xfffUL), 0x1000, PROT_READ | PROT_WRITE | PROT_EXEC);
    mprotect((void *)(IRT_GUN_AIM & ~0xfffUL), 0x2000, PROT_READ | PROT_WRITE | PROT_EXEC);
    if (*(unsigned char *)IRT_GUN_CONNECTED == 0xe9 && *(unsigned char *)IRT_GUN_AIM == 0x48) {
        write_abs_jmp((unsigned char *)IRT_GUN_CONNECTED, (uint64_t)gun_connected);
        write_abs_jmp((unsigned char *)IRT_GUN_AIM, (uint64_t)gun_aim);
    } else {
        fprintf(stderr, "[rio2pad] unexpected gun getter code, not hooking guns\n");
    }
    streamweb_start();
    pthread_t th;
    pthread_create(&th, NULL, pad_thread, NULL);
    pthread_detach(th);
}
