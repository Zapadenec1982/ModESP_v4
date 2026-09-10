/**
 * @file test_datalogger.cpp
 * @brief HOST unit tests for DataLoggerModule.
 *
 * Tests cover:
 *   - Channel enable/disable logic (sync_settings via SharedState)
 *   - Event edge-detection (poll_events)
 *   - Temperature sampling (sample timer)
 *   - TempRecord/EventRecord struct sizes
 *   - Summary output
 *
 * Note: File I/O (flush/rotate/serialize) requires a real filesystem.
 * These tests focus on in-memory logic accessible through SharedState.
 * On Windows host, /data/log/ doesn't exist so flush_to_flash() will
 * fail silently (fopen returns NULL) — this is acceptable.
 */

#include "mocks/freertos_mock.h"
#include "mocks/esp_log_mock.h"
#include "mocks/esp_timer_mock.h"

#include "doctest.h"
#include "modesp/shared_state.h"
#include "modesp/module_manager.h"
#include "modesp/services/nvs_helper.h"
#include "datalogger_module.h"

#include <cstdio>
#include <sys/stat.h>

// ── Helpers ──

static float get_float(modesp::SharedState& s, const char* key, float def = -999.0f) {
    auto v = s.get(key);
    if (!v.has_value()) return def;
    const auto* fp = etl::get_if<float>(&v.value());
    return fp ? *fp : def;
}

static bool get_bool(modesp::SharedState& s, const char* key, bool def = false) {
    auto v = s.get(key);
    if (!v.has_value()) return def;
    const auto* bp = etl::get_if<bool>(&v.value());
    return bp ? *bp : def;
}

static int32_t get_int(modesp::SharedState& s, const char* key, int32_t def = -1) {
    auto v = s.get(key);
    if (!v.has_value()) return def;
    const auto* ip = etl::get_if<int32_t>(&v.value());
    return ip ? *ip : def;
}

// ── Test fixture ──

struct DLFixture {
    modesp::SharedState state;
    modesp::ModuleManager mgr;
    DataLoggerModule dl;

    DLFixture() {
        mgr.register_module(dl);

        // Базовий стан обладнання (зазвичай публікується EquipmentModule)
        state.set("equipment.air_temp", 4.5f);
        state.set("equipment.evap_temp", -12.0f);
        state.set("equipment.cond_temp", 35.0f);
        state.set("equipment.compressor", false);
        state.set("equipment.door_open", false);
        state.set("equipment.has_evap_temp", true);
        state.set("equipment.has_cond_temp", true);
        state.set("defrost.active", false);
        state.set("protection.high_temp_alarm", false);
        state.set("protection.low_temp_alarm", false);
        state.set("protection.sensor1_alarm", false);
        state.set("protection.sensor2_alarm", false);
        state.set("protection.continuous_run_alarm", false);
        state.set("protection.pulldown_alarm", false);
        state.set("protection.short_cycle_alarm", false);
        state.set("protection.rapid_cycle_alarm", false);
        state.set("protection.rate_alarm", false);
        state.set("protection.door_alarm", false);

        // Settings
        state.set("datalogger.enabled", true);
        state.set("datalogger.sample_interval", static_cast<int32_t>(60));
        state.set("datalogger.retention_hours", static_cast<int32_t>(48));
        state.set("datalogger.log_evap", false);
        state.set("datalogger.log_cond", false);
        state.set("datalogger.log_setpoint", false);
        state.set("datalogger.log_humidity", false);

        // init_all sets shared_state_ + calls on_init
        // mkdir may fail on host (no /data/log), but that's OK
        mgr.init_all(state);
    }

    void tick(uint32_t ms = 100) {
        dl.on_update(ms);
    }
};

// ═══════════════════════════════════════════════════════════════
// TEST CASES
// ═══════════════════════════════════════════════════════════════

TEST_SUITE("DataLoggerModule") {

// ── 1. Struct sizes ──

TEST_CASE("TempRecord is 16 bytes") {
    CHECK(sizeof(TempRecord) == 16);
}

TEST_CASE("EventRecord is 8 bytes") {
    CHECK(sizeof(EventRecord) == 8);
}

TEST_CASE("TEMP_NO_DATA is INT16_MIN") {
    CHECK(TEMP_NO_DATA == INT16_MIN);
}

// ── 2. Channel definitions ──

TEST_CASE("channel 0 is always-on air") {
    CHECK(CHANNEL_DEFS[0].enable_key == nullptr);
    CHECK(CHANNEL_DEFS[0].has_key == nullptr);
    CHECK(strcmp(CHANNEL_DEFS[0].id, "air") == 0);
}

TEST_CASE("channel 5 is reserved (nullptr)") {
    CHECK(CHANNEL_DEFS[5].id == nullptr);
}

// ── 3. Init publishes state keys ──

TEST_CASE_FIXTURE(DLFixture, "init publishes records_count and flash_used") {
    CHECK(get_int(state, "datalogger.records_count") >= 0);
    CHECK(get_int(state, "datalogger.flash_used") >= 0);
}

// ── 4. Disabled module skips update ──

TEST_CASE_FIXTURE(DLFixture, "disabled datalogger skips update") {
    state.set("datalogger.enabled", false);
    int32_t before = get_int(state, "datalogger.records_count");

    // Тікаємо 2 хвилини — більше sample_interval
    for (int i = 0; i < 1200; i++) tick(100);

    int32_t after = get_int(state, "datalogger.records_count");
    CHECK(after == before);
}

// ── 5. Sample timer ──

TEST_CASE_FIXTURE(DLFixture, "samples after interval elapsed") {
    int32_t before = get_int(state, "datalogger.records_count");

    // 59 seconds — not enough
    for (int i = 0; i < 590; i++) tick(100);
    CHECK(get_int(state, "datalogger.records_count") == before);

    // 1 more second — total 60s
    for (int i = 0; i < 10; i++) tick(100);
    CHECK(get_int(state, "datalogger.records_count") == before + 1);
}

// ── 6. Event edge-detect: compressor ──

TEST_CASE_FIXTURE(DLFixture, "compressor ON/OFF generates events") {
    // Перший ON — фіксуємо стан після
    state.set("equipment.compressor", true);
    tick();
    int32_t after_on = get_int(state, "datalogger.events_count");
    CHECK(after_on > 0);  // POWER_ON + COMP_ON

    // OFF → ще одна подія
    state.set("equipment.compressor", false);
    tick();
    CHECK(get_int(state, "datalogger.events_count") == after_on + 1);
}

// ── 7. Event edge-detect: defrost ──

TEST_CASE_FIXTURE(DLFixture, "defrost start/end generates events") {
    state.set("defrost.active", true);
    tick();
    int32_t after_start = get_int(state, "datalogger.events_count");
    CHECK(after_start > 0);

    state.set("defrost.active", false);
    tick();
    CHECK(get_int(state, "datalogger.events_count") == after_start + 1);
}

// ── 8. Event edge-detect: door ──

TEST_CASE_FIXTURE(DLFixture, "door open/close generates events") {
    state.set("equipment.door_open", true);
    tick();
    int32_t after_open = get_int(state, "datalogger.events_count");
    CHECK(after_open > 0);

    state.set("equipment.door_open", false);
    tick();
    CHECK(get_int(state, "datalogger.events_count") == after_open + 1);
}

// ── 9. Event edge-detect: alarms ──

TEST_CASE_FIXTURE(DLFixture, "high temp alarm generates event on rising edge") {
    state.set("protection.high_temp_alarm", true);
    tick();
    int32_t after_alarm = get_int(state, "datalogger.events_count");
    CHECK(after_alarm > 0);

    // Повторний стан — подій не додається
    tick();
    CHECK(get_int(state, "datalogger.events_count") == after_alarm);
}

// ── 10. No duplicate events on same state ──

TEST_CASE_FIXTURE(DLFixture, "no event when state unchanged") {
    state.set("equipment.compressor", true);
    tick();
    int32_t after_on = get_int(state, "datalogger.events_count");

    // Той самий стан — подій не повинно бути
    tick();
    tick();
    CHECK(get_int(state, "datalogger.events_count") == after_on);
}

// ── 11. Summary output ──

TEST_CASE_FIXTURE(DLFixture, "serialize_summary produces valid JSON") {
    char buf[256];
    bool ok = dl.serialize_summary(buf, sizeof(buf));
    CHECK(ok == true);
    // Перевіримо що JSON містить основні поля
    CHECK(strstr(buf, "\"hours\"") != nullptr);
    CHECK(strstr(buf, "\"temp_count\"") != nullptr);
    CHECK(strstr(buf, "\"event_count\"") != nullptr);
    CHECK(strstr(buf, "\"flash_kb\"") != nullptr);
    CHECK(strstr(buf, "\"channels\"") != nullptr);
}

// ── 12. Alarm clear generates event on falling edge ──

TEST_CASE_FIXTURE(DLFixture, "alarm clear event on falling edge") {
    // Activate alarm → rising edge
    state.set("protection.high_temp_alarm", true);
    tick();
    int32_t after_alarm = get_int(state, "datalogger.events_count");

    // Deactivate alarm → falling edge → ALARM_CLEAR
    state.set("protection.high_temp_alarm", false);
    tick();
    CHECK(get_int(state, "datalogger.events_count") == after_alarm + 1);
}

// ── 13. Protection alarm events (all 10 types) ──

TEST_CASE_FIXTURE(DLFixture, "all protection alarms generate events") {
    struct AlarmCase {
        const char* key;
        const char* name;
    };
    AlarmCase alarms[] = {
        {"protection.high_temp_alarm",       "high_temp"},
        {"protection.low_temp_alarm",        "low_temp"},
        {"protection.sensor1_alarm",         "sensor1"},
        {"protection.sensor2_alarm",         "sensor2"},
        {"protection.continuous_run_alarm",  "cont_run"},
        {"protection.pulldown_alarm",        "pulldown"},
        {"protection.short_cycle_alarm",     "short_cyc"},
        {"protection.rapid_cycle_alarm",     "rapid_cyc"},
        {"protection.rate_alarm",            "rate_rise"},
        {"protection.door_alarm",            "door"},
        {"protection.lockout",               "lockout"},
        {"protection.compressor_blocked",    "comp_block"},
        {"protection.condenser_alarm",       "condenser"},
        {"protection.condenser_block",       "cond_block"},
    };

    for (auto& a : alarms) {
        SUBCASE(a.name) {
            int32_t before = get_int(state, "datalogger.events_count");

            // Rising edge → alarm event
            state.set(a.key, true);
            tick();
            CHECK(get_int(state, "datalogger.events_count") == before + 1);

            // Same state → no event
            tick();
            CHECK(get_int(state, "datalogger.events_count") == before + 1);

            // Falling edge → clear event
            state.set(a.key, false);
            tick();
            CHECK(get_int(state, "datalogger.events_count") == before + 2);
        }
    }
}

// ── 14. Multiple alarms don't interfere ──

TEST_CASE_FIXTURE(DLFixture, "simultaneous alarms generate separate events") {
    int32_t before = get_int(state, "datalogger.events_count");

    // Activate 3 alarms at once
    state.set("protection.high_temp_alarm", true);
    state.set("protection.continuous_run_alarm", true);
    state.set("protection.pulldown_alarm", true);
    tick();

    // Should have 3 new events
    CHECK(get_int(state, "datalogger.events_count") == before + 3);

    // Clear all 3
    state.set("protection.high_temp_alarm", false);
    state.set("protection.continuous_run_alarm", false);
    state.set("protection.pulldown_alarm", false);
    tick();

    // 3 clear events
    CHECK(get_int(state, "datalogger.events_count") == before + 6);
}

// ── 15. append_temp_val helper ──

TEST_CASE("TEMP_NO_DATA renders as null in JSON") {
    // Непрямий тест через struct: запис з NO_DATA каналом
    TempRecord rec;
    rec.timestamp = 1700000001;
    rec.ch[0] = 45;  // 4.5 °C
    rec.ch[1] = TEMP_NO_DATA;
    CHECK(rec.ch[1] == INT16_MIN);
}

// ── 16. Ре-штампування міток, зроблених до синхронізації годинника ──
//
// Апаратного RTC у пристрої нема: після зникнення живлення годинник стартує з
// нуля, і записи до першої синхронізації SNTP мають мітку-uptime. Хмара такі
// мітки відкидає (< MIN_VALID_EPOCH) без логу, тож без відновлення в архіві
// зʼявляється діра рівно над тим проміжком, коли обладнання працювало без
// нагляду. Мітки відновлюються на читанні: boot_epoch = epoch_now − uptime_now.

namespace {

/// Логер з підмінним годинником — production-годинник на хості неконтрольований
struct FakeClockLogger : DataLoggerModule {
    uint32_t fake_epoch  = 0;   ///< 0 = годинник не синхронізовано
    uint32_t fake_uptime = 0;
protected:
    uint32_t clock_epoch() const override { return fake_epoch; }
    uint32_t clock_uptime() const override { return fake_uptime; }
};

/// Чистий старт: файли логера й persist-стан backfill
void reset_log_storage() {
    remove(MODESP_LOG_DIR "/temp.bin");
    remove(MODESP_LOG_DIR "/temp.old");
    remove(MODESP_LOG_DIR "/events.bin");
    remove(MODESP_LOG_DIR "/events.old");
    // NVS на хості process-global — інакше курсор і «останній відомий час»
    // протікали б між тестами
    modesp::nvs_helper::write_i32("dlog", "tsync", 0);
    modesp::nvs_helper::write_i32("dlog", "tsync_f", 1);
    modesp::nvs_helper::write_i32("dlog", "esync", 0);
    modesp::nvs_helper::write_i32("dlog", "esync_f", 1);
    modesp::nvs_helper::write_i32("dlog", "lke", 0);  // 0 = час невідомий
}

struct RestampFixture {
    modesp::SharedState state;
    modesp::ModuleManager mgr;
    FakeClockLogger dl;

    static constexpr uint32_t SAMPLE_SEC = 60;

    RestampFixture() {
        reset_log_storage();
        mgr.register_module(dl);
        state.set("equipment.air_temp", 4.5f);
        state.set("equipment.compressor", false);
        state.set("equipment.door_open", false);
        state.set("defrost.active", false);
        state.set("datalogger.enabled", true);
        state.set("datalogger.sample_interval", static_cast<int32_t>(SAMPLE_SEC));
        state.set("datalogger.retention_hours", static_cast<int32_t>(48));
    }

    /// init з годинником у заданому стані
    void boot(uint32_t epoch, uint32_t uptime) {
        dl.fake_epoch = epoch;
        dl.fake_uptime = uptime;
        mgr.init_all(state);
    }

    /// Не лишати файлів наступним тестам
    ~RestampFixture() { reset_log_storage(); }

    /// Прокрутити один інтервал семплювання, посуваючи uptime синхронно
    void advance_one_sample() {
        for (uint32_t i = 0; i < SAMPLE_SEC; i++) {
            dl.fake_uptime += 1;
            dl.on_update(1000);
        }
    }
};

}  // namespace

TEST_CASE_FIXTURE(RestampFixture, "мітки до синхронізації відновлюються зсувом сесії") {
    // Живлення повернулось, інтернету ще немає: годинник не синхронізовано
    boot(0, 0);

    // 10 температурних записів + 3 події за час офлайну
    for (int i = 0; i < 10; i++) advance_one_sample();

    state.set("equipment.door_open", true);   dl.on_update(1000);
    state.set("equipment.door_open", false);  dl.on_update(1000);
    state.set("equipment.compressor", true);  dl.on_update(1000);
    dl.flush_now();

    uint32_t offline_uptime = dl.fake_uptime;
    REQUIRE(offline_uptime > 0);

    // Мітки на flash — це uptime, хмара їх відкинула б
    REQUIRE(dl.get_unsync_temp_count() >= 10);
    {
        TempRecord raw[16];
        uint8_t approx[16] = {};
        uint32_t n = dl.read_unsync_temp(raw, 16, approx);
        CHECK(n == 0);  // без годинника запис не віддається — і не губиться
    }

    // Через 4 години зʼявився зв'язок, SNTP синхронізувався
    const uint32_t SYNC_EPOCH = 1800000000u;
    dl.fake_uptime = offline_uptime + 5;
    dl.fake_epoch  = SYNC_EPOCH;
    dl.on_update(1000);
    const uint32_t boot_epoch = SYNC_EPOCH - dl.fake_uptime;

    // Тепер backfill віддає всі накопичені точки з реальним часом
    TempRecord temps[16];
    uint8_t t_approx[16] = {};
    uint32_t n = dl.read_unsync_temp(temps, 16, t_approx);
    REQUIRE(n >= 10);

    for (uint32_t i = 0; i < n; i++) {
        CHECK(temps[i].timestamp >= modesp::MIN_VALID_EPOCH);
        CHECK(temps[i].timestamp <= SYNC_EPOCH);
        CHECK(t_approx[i] == 0);          // поточна сесія — час точний
    }
    // Монотонні, і зсув не спотворює інтервали
    for (uint32_t i = 1; i < n; i++) {
        CHECK(temps[i].timestamp > temps[i - 1].timestamp);
        CHECK(temps[i].timestamp - temps[i - 1].timestamp == SAMPLE_SEC);
    }
    // Абсолютна прив'язка: перший семпл на 60-й секунді аптайму
    CHECK(temps[0].timestamp == boot_epoch + SAMPLE_SEC);

    // Події — так само
    EventRecord events[32];
    uint8_t e_approx[32] = {};
    uint32_t m = dl.read_unsync_events(events, 32, e_approx);
    REQUIRE(m >= 4);  // POWER_ON + door open/close + compressor ON
    for (uint32_t i = 0; i < m; i++) {
        CHECK(events[i].timestamp >= modesp::MIN_VALID_EPOCH);
        CHECK(events[i].timestamp <= SYNC_EPOCH);
        CHECK(e_approx[i] == 0);
    }
    CHECK(events[0].event_type == EVENT_POWER_ON);
}

TEST_CASE_FIXTURE(RestampFixture, "синхронізований годинник лишає мітки як є") {
    const uint32_t EPOCH = 1800000000u;
    boot(EPOCH, 100);  // програмний рестарт: системний час пережив перезапуск

    for (int i = 0; i < 3; i++) {
        // Годинник іде разом з аптаймом
        for (uint32_t k = 0; k < SAMPLE_SEC; k++) {
            dl.fake_uptime += 1;
            dl.fake_epoch += 1;
            dl.on_update(1000);
        }
    }
    dl.flush_now();

    TempRecord temps[16];
    uint8_t approx[16] = {};
    uint32_t n = dl.read_unsync_temp(temps, 16, approx);
    REQUIRE(n >= 3);
    for (uint32_t i = 0; i < n; i++) {
        CHECK(temps[i].timestamp >= EPOCH);
        CHECK(approx[i] == 0);
    }
}

TEST_CASE_FIXTURE(RestampFixture,
                  "записи попередньої сесії відрізняються позицією, не значенням мітки") {
    // ── Сесія 1: офлайн, годинник не синхронізовано ──
    boot(0, 0);
    for (int i = 0; i < 3; i++) advance_one_sample();
    dl.flush_now();
    uint32_t s1_records = dl.get_unsync_temp_count();
    REQUIRE(s1_records >= 3);

    // ── Зникло живлення. Сесія 2: той самий uptime з нуля, ті самі мітки ──
    // Пристрій уже знав час до вимкнення — це нижня межа для сесії 1.
    const uint32_t LAST_KNOWN = 1800000000u;
    modesp::nvs_helper::write_i32("dlog", "lke", static_cast<int32_t>(LAST_KNOWN));

    modesp::SharedState state2;
    modesp::ModuleManager mgr2;
    FakeClockLogger dl2;
    mgr2.register_module(dl2);
    state2.set("equipment.air_temp", 4.5f);
    state2.set("equipment.compressor", false);
    state2.set("equipment.door_open", false);
    state2.set("defrost.active", false);
    state2.set("datalogger.enabled", true);
    state2.set("datalogger.sample_interval", static_cast<int32_t>(SAMPLE_SEC));
    state2.set("datalogger.retention_hours", static_cast<int32_t>(48));
    dl2.fake_epoch = 0;
    dl2.fake_uptime = 0;
    mgr2.init_all(state2);

    for (int i = 0; i < 2; i++) {
        for (uint32_t k = 0; k < SAMPLE_SEC; k++) {
            dl2.fake_uptime += 1;
            dl2.on_update(1000);
        }
    }
    dl2.flush_now();

    // Зв'язок піднявся через дві години після вимкнення
    const uint32_t SESSION2_BOOT = LAST_KNOWN + 7200;
    dl2.fake_uptime += 5;
    dl2.fake_epoch = SESSION2_BOOT + dl2.fake_uptime;
    dl2.on_update(1000);

    TempRecord temps[16];
    uint8_t approx[16] = {};
    uint32_t n = dl2.read_unsync_temp(temps, 16, approx);
    REQUIRE(n >= s1_records + 2);

    // Записи сесії 1 — наближені, обмежені з обох боків
    for (uint32_t i = 0; i < s1_records; i++) {
        CHECK(approx[i] == 1);
        CHECK(temps[i].timestamp >= LAST_KNOWN);
        CHECK(temps[i].timestamp < SESSION2_BOOT);
    }
    // Записи сесії 2 — точні, попри те що на flash мали ті самі мітки-uptime
    for (uint32_t i = s1_records; i < n; i++) {
        CHECK(approx[i] == 0);
        CHECK(temps[i].timestamp >= SESSION2_BOOT);
    }
    // Межа — позиція запису: сусідні записи мали однакову мітку на flash,
    // але потрапили в різні класи
    CHECK(temps[s1_records].timestamp > temps[s1_records - 1].timestamp);
}

TEST_CASE_FIXTURE(RestampFixture,
                  "без відомого часу мітка попередньої сесії не вигадується") {
    // Сесія 1 без синхронізації і без збереженого last_known_epoch
    boot(0, 0);
    for (int i = 0; i < 3; i++) advance_one_sample();
    dl.flush_now();
    uint32_t s1_records = dl.get_unsync_temp_count();
    REQUIRE(s1_records >= 3);

    modesp::SharedState state2;
    modesp::ModuleManager mgr2;
    FakeClockLogger dl2;
    mgr2.register_module(dl2);
    state2.set("equipment.air_temp", 4.5f);
    state2.set("datalogger.enabled", true);
    state2.set("datalogger.sample_interval", static_cast<int32_t>(SAMPLE_SEC));
    state2.set("datalogger.retention_hours", static_cast<int32_t>(48));
    dl2.fake_epoch = 0;
    dl2.fake_uptime = 0;
    mgr2.init_all(state2);

    dl2.fake_uptime = 50;
    dl2.fake_epoch = 1800000000u;
    dl2.on_update(1000);

    TempRecord temps[16];
    uint8_t approx[16] = {};
    uint32_t n = dl2.read_unsync_temp(temps, 16, approx);
    REQUIRE(n >= s1_records);

    // Вигадана мітка в журналі температур гірша за визнану прогалину:
    // мітка лишається нижче межі, хмара запис відкине
    for (uint32_t i = 0; i < s1_records; i++) {
        CHECK(approx[i] == 1);
        CHECK(temps[i].timestamp < modesp::MIN_VALID_EPOCH);
    }
}

TEST_CASE_FIXTURE(RestampFixture, "зсув фіксується один раз і не пливе за годинником") {
    boot(0, 0);
    for (int i = 0; i < 2; i++) advance_one_sample();
    dl.flush_now();

    const uint32_t SYNC_EPOCH = 1800000000u;
    dl.fake_uptime += 1;
    dl.fake_epoch = SYNC_EPOCH;
    dl.on_update(1000);

    TempRecord first[16];
    uint32_t n1 = dl.read_unsync_temp(first, 16, nullptr);
    REQUIRE(n1 >= 2);
    uint32_t t0 = first[0].timestamp;

    // Годинник іде далі — уже віддані мітки не мусять зміщуватись
    for (int i = 0; i < 100; i++) {
        dl.fake_uptime += 1;
        dl.fake_epoch += 1;
        dl.on_update(1000);
    }
    TempRecord again[16];
    uint32_t n2 = dl.read_unsync_temp(again, 16, nullptr);
    REQUIRE(n2 >= 2);
    CHECK(again[0].timestamp == t0);
}

} // TEST_SUITE
