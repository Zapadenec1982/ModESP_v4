#pragma once
/**
 * @brief DataLogger module — multi-channel temperature & event logging to LittleFS.
 *
 * Samples up to 6 configurable channels every N seconds, logs equipment events
 * (compressor, defrost, alarms, door, power) on change.
 * Append-only files with rotate. Streaming chunked JSON via HTTP.
 */

#include "modesp/base_module.h"
#include "modesp/backfill_provider.h"
#include <esp_http_server.h>
#include <etl/vector.h>
#include <cstdint>
#include <cstddef>
#include <climits>

/// Корінь файлів логера на LittleFS. Перевизначається в host-тестах
/// (-DMODESP_LOG_DIR="..."), щоб flush/rotate/backfill тестувались без прав
/// на /data і без залежності від платформи.
#ifndef MODESP_LOG_DIR
#define MODESP_LOG_DIR "/data/log"
#endif

/// Sentinel: канал не логується або датчик відсутній
static constexpr int16_t TEMP_NO_DATA = INT16_MIN;  // -32768

/// Максимум каналів у записі
static constexpr int MAX_CHANNELS = 6;

/// Визначення каналу (compile-time)
struct ChannelDef {
    const char* id;          ///< "air", "evap", "cond", "setpoint", "humidity"
    const char* state_key;   ///< "equipment.air_temp" — звідки читати значення
    const char* enable_key;  ///< "datalogger.log_evap" — toggle (nullptr = завжди)
    const char* has_key;     ///< "equipment.has_evap_temp" — потрібен hardware (nullptr = ні)
};

/// Таблиця каналів (порядок = порядок у бінарному записі)
static constexpr ChannelDef CHANNEL_DEFS[MAX_CHANNELS] = {
    {"air",      "equipment.air_temp",      nullptr,                    nullptr                     },
    {"evap",     "equipment.evap_temp",     "datalogger.log_evap",      "equipment.has_evap_temp"   },
    {"cond",     "equipment.cond_temp",     "datalogger.log_cond",      "equipment.has_cond_temp"   },
    {"setpoint", "thermostat.setpoint",     "datalogger.log_setpoint",  nullptr                     },
    {"humidity", "equipment.humidity",      "datalogger.log_humidity",  "equipment.has_humidity"    },
    {nullptr,    nullptr,                   nullptr,                    nullptr                     },
};

/// Запис температури (16 bytes, 6 каналів)
struct TempRecord {
    uint32_t timestamp;      ///< UNIX epoch (секунди) або uptime_sec
    int16_t  ch[MAX_CHANNELS]; ///< Канали ×10 (TEMP_NO_DATA = немає даних)
};
static_assert(sizeof(TempRecord) == 16, "TempRecord must be 16 bytes");

/// Тип події.
///
/// НОМЕРИ — КОНТРАКТ З ПОЛЬОВИМИ ПРИСТРОЯМИ. У флеші вже прошитих контролерів
/// лежать записи зі старими номерами, тож перенумеровувати не можна ніколи:
/// лише додавати в кінець. Хмара підписує архівні події за цими номерами.
///
/// `@cloud <name>` — канонічне імʼя типу в хмарі. Без анотації імʼя виводиться
/// механічно (EVENT_ прибирається, решта в нижній регістр), тож анотація
/// потрібна лише там, де скорочення треба розгорнути. Генератор
/// (tools/generate_ui.py) віддає таблицю в docs/event_types.json — це той файл,
/// з яким хмара звіряє свою таблицю в CI.
enum EventType : uint8_t {
    EVENT_COMPRESSOR_ON   = 1,
    EVENT_COMPRESSOR_OFF  = 2,
    EVENT_DEFROST_START   = 3,
    EVENT_DEFROST_END     = 4,
    EVENT_ALARM_HIGH      = 5,   ///< @cloud alarm_high_temp
    EVENT_ALARM_LOW       = 6,   ///< @cloud alarm_low_temp
    EVENT_ALARM_CLEAR     = 7,
    EVENT_DOOR_OPEN       = 8,
    EVENT_DOOR_CLOSE      = 9,
    EVENT_POWER_ON        = 10,
    // Phase 17 — protection alarms
    EVENT_ALARM_SENSOR1   = 11,
    EVENT_ALARM_SENSOR2   = 12,
    EVENT_ALARM_CONT_RUN  = 13,  ///< @cloud alarm_continuous_run
    EVENT_ALARM_PULLDOWN  = 14,
    EVENT_ALARM_SHORT_CYC = 15,  ///< @cloud alarm_short_cycle
    EVENT_ALARM_RAPID_CYC = 16,  ///< @cloud alarm_rapid_cycle
    EVENT_ALARM_RATE_RISE = 17,  ///< @cloud alarm_rate
    EVENT_ALARM_DOOR      = 18,
    // Escalation / condenser — закриває audit-gap (lockout/block раніше не логувались)
    EVENT_ALARM_LOCKOUT    = 19,  ///< permanent lockout (manual reset)
    EVENT_ALARM_COMP_BLOCK = 20,  ///< @cloud alarm_compressor_block — forced-off (continuous run)
    EVENT_ALARM_CONDENSER  = 21,  ///< condenser over-temp (level 1)
    EVENT_ALARM_COND_BLOCK = 22,  ///< @cloud alarm_condenser_block — condenser block (level 2, manual reset)
};

/// Запис події (8 bytes, aligned)
struct EventRecord {
    uint32_t timestamp;    ///< UNIX epoch або uptime_sec
    uint8_t  event_type;   ///< EventType
    uint8_t  _pad[3];      ///< alignment
};
static_assert(sizeof(EventRecord) == 8, "EventRecord must be 8 bytes");

// Ре-штампування міток (read_and_restamp) працює з обома типами записів через
// зсув 0 — мітка мусить лежати першою в обох.
static_assert(offsetof(TempRecord, timestamp) == 0, "timestamp must be first in TempRecord");
static_assert(offsetof(EventRecord, timestamp) == 0, "timestamp must be first in EventRecord");

class DataLoggerModule : public modesp::BaseModule, public modesp::BackfillProvider {
public:
    DataLoggerModule();

    bool on_init() override;
    void on_update(uint32_t dt_ms) override;
    void on_stop() override;

    /// Стрімінг логу як chunked JSON в HTTP response
    esp_err_t serialize_log_chunked(httpd_req_t* req, int hours) const;

    /// Стислі лічильники для /api/log/summary
    bool serialize_summary(char* buf, size_t buf_size) const;

    /// Примусовий flush RAM буферів на flash (виклик при disconnect)
    void flush_now();

    // ── BackfillProvider interface ──
    uint32_t get_unsync_temp_count() override;
    uint32_t read_unsync_temp(void* buf, uint32_t max_count,
                              uint8_t* approx_out = nullptr) override;
    void advance_temp_sync(uint32_t count) override;
    uint32_t get_unsync_event_count() override;
    uint32_t read_unsync_events(void* buf, uint32_t max_count,
                                uint8_t* approx_out = nullptr) override;
    void advance_event_sync(uint32_t count) override;
    void on_disconnect_flush() override;
    void save_sync_position() override;

protected:
    /// Системний UNIX-час у секундах (0 = годинник недоступний).
    /// virtual — seam для host-тестів: годинник підміняється підкласом.
    virtual uint32_t clock_epoch() const;

    /// Монотонний uptime у секундах від старту (переживає лише поточну сесію).
    /// virtual — seam для host-тестів.
    virtual uint32_t clock_uptime() const;

private:
    // ── RAM буфери ──
    etl::vector<TempRecord, 16>   temp_buf_;
    etl::vector<EventRecord, 32>  event_buf_;

    // ── Попередній стан для edge-detect ──
    bool prev_compressor_     = false;
    bool prev_defrost_active_ = false;
    bool prev_door_open_      = false;
    bool prev_alarm_high_     = false;
    bool prev_alarm_low_      = false;
    bool prev_sensor1_alarm_  = false;
    bool prev_sensor2_alarm_  = false;
    bool prev_cont_run_alarm_ = false;
    bool prev_pulldown_alarm_ = false;
    bool prev_short_cyc_alarm_= false;
    bool prev_rapid_cyc_alarm_= false;
    bool prev_rate_alarm_     = false;
    bool prev_door_alarm_     = false;
    bool prev_lockout_        = false;
    bool prev_comp_block_     = false;
    bool prev_condenser_      = false;
    bool prev_cond_block_     = false;

    // ── Таймери ──
    uint32_t sample_timer_ms_ = 0;
    uint32_t flush_timer_ms_  = 0;

    // ── Налаштування (cached) ──
    int32_t  sample_interval_ms_ = 60000;
    int32_t  retention_hours_    = 48;
    bool     ch_enabled_[MAX_CHANNELS] = {true, false, false, false, false, false};

    // ── Статистика ──
    uint32_t temp_count_  = 0;
    uint32_t event_count_ = 0;
    uint32_t flash_used_kb_ = 0;

    // ── Backfill sync state ──
    uint32_t temp_sync_offset_ = 0;
    uint8_t  temp_sync_file_ = 1;
    uint32_t event_sync_offset_ = 0;
    uint8_t  event_sync_file_ = 1;
    uint32_t nvs_write_count_ = 0;

    // ── Відновлення міток, зроблених до синхронізації годинника ──
    //
    // Апаратного RTC у пристрої немає, тож після зникнення живлення годинник
    // стартує з нуля і записи до першої синхронізації SNTP мають мітку-uptime.
    // Хмара такі мітки відкидає (< MIN_VALID_EPOCH), тому вони відновлюються
    // на читанні: uptime монотонний від старту, а в момент синхронізації відомі
    // обидві величини, отже boot_epoch = epoch_now − uptime_now, і далі
    // t_real = t_uptime + boot_epoch. Похибка — лише похибка самого SNTP.
    //
    // Рівняння діє в межах ОДНОЇ сесії. Записи попередніх сесій відрізняються
    // за позицією запису (межа знімається на старті), і для них час лишається
    // наближеним — точний відновити без RTC неможливо.

    /// epoch на момент uptime == 0. 0 = годинник у цій сесії ще не синхронізовано.
    uint32_t boot_epoch_ = 0;
    /// Останній epoch, відомий пристрою ДО цього завантаження (з NVS).
    /// Нижня межа для записів попередніх сесій. 0 = невідомо.
    uint32_t last_known_epoch_ = 0;
    /// Межа «поточна сесія / попередні»: позиція запису на старті сесії.
    uint32_t temp_session_offset_ = 0;
    uint8_t  temp_session_file_ = 1;
    uint32_t event_session_offset_ = 0;
    uint8_t  event_session_file_ = 1;
    /// Таймер періодичної фіксації last_known_epoch у NVS
    uint32_t epoch_save_timer_ms_ = 0;

    void load_sync_pos();
    void save_sync_pos();
    void capture_session_start();
    void update_boot_epoch(uint32_t dt_ms);
    /// Ре-штампування однієї мітки. false = віддавати запис ще не можна
    /// (годинник не синхронізовано — чекаємо, щоб не втратити дані).
    bool restamp(uint32_t& ts, bool in_current_session, bool& approx) const;
    /// Читання батчу з ре-штампуванням міток (спільне для temp і events)
    uint32_t read_and_restamp(const char* path, size_t record_size,
                              uint8_t file_idx, uint32_t byte_offset,
                              uint8_t session_file, uint32_t session_offset,
                              void* buf, uint32_t max_count, uint8_t* approx_out);
    uint32_t count_records_in_file(const char* path, size_t record_size) const;
    uint32_t read_records_from_file(const char* path, size_t record_size,
                                     uint32_t byte_offset, void* buf, uint32_t max_count);

    // ── Внутрішні методи ──
    void sync_settings();
    bool flush_to_flash();
    void rotate_if_needed(const char* path, size_t max_size);
    /// detail — для EVENT_ALARM_CLEAR: код SET-події алярму, що скинувся
    /// (зберігається в EventRecord._pad[0] для звʼязку clear↔source).
    void log_event(EventType type, uint8_t detail = 0);
    uint32_t current_timestamp() const;
    void update_flash_used();
    void poll_events();
    void migrate_old_format();

    /// Допоміжна: int16 → JSON "null" або число
    static int append_temp_val(char* buf, size_t sz, int16_t val);

    static constexpr const char* LOG_DIR        = MODESP_LOG_DIR;
    static constexpr const char* TEMP_FILE      = MODESP_LOG_DIR "/temp.bin";
    static constexpr const char* TEMP_OLD_FILE  = MODESP_LOG_DIR "/temp.old";
    static constexpr const char* EVENT_FILE     = MODESP_LOG_DIR "/events.bin";
    static constexpr const char* EVENT_OLD_FILE = MODESP_LOG_DIR "/events.old";
    static constexpr const char* TRUNC_TMP_FILE = MODESP_LOG_DIR "/_trunc.tmp";
    static constexpr size_t      EVENT_MAX_SIZE = 16384;  // 16 KB hard limit
    static constexpr uint32_t    FLUSH_INTERVAL_MS = 600000;  // 10 хвилин
    /// Як часто фіксувати last_known_epoch у NVS. 15 хв = 96 записів/добу —
    /// компроміс між точністю нижньої межі й зносом NVS.
    static constexpr uint32_t    EPOCH_SAVE_INTERVAL_MS = 900000;  // 15 хвилин
};
