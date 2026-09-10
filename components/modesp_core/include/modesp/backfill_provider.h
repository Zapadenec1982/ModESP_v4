#pragma once
/**
 * @brief Interface for providing historical data for backfill after MQTT reconnect.
 *
 * DataLogger implements this to bridge with MqttService without direct coupling.
 * Lives in modesp_core to avoid circular dependencies between mqtt and datalogger.
 */

#include <cstdint>

namespace modesp {

/// Мінімальна валідна UNIX-мітка (~2023-11-14). Нижче межі мітка є uptime, а не
/// epoch: годинник ще не синхронізовано з SNTP, а апаратного RTC у пристрої немає.
/// Той самий поріг, що MIN_EPOCH у хмарі (backend/src/services/mqtt.js) — записи
/// нижче межі вона відкидає без логу, тож віддавати їх не має сенсу.
static constexpr uint32_t MIN_VALID_EPOCH = 1700000000;

class BackfillProvider {
public:
    virtual ~BackfillProvider() = default;

    /// Number of unsynced temp records (across .old + current files)
    virtual uint32_t get_unsync_temp_count() = 0;

    /// Read up to max_count temp records into buf, return actual count.
    /// approx_out — опційний масив на max_count байтів: 1 = мітка наближена
    /// (відновлена для сесії до синхронізації годинника), 0 = мітка точна.
    virtual uint32_t read_unsync_temp(void* buf, uint32_t max_count,
                                      uint8_t* approx_out = nullptr) = 0;

    /// Advance temp sync position by count records
    virtual void advance_temp_sync(uint32_t count) = 0;

    /// Number of unsynced event records
    virtual uint32_t get_unsync_event_count() = 0;

    /// Read up to max_count event records into buf, return actual count.
    /// approx_out — як у read_unsync_temp().
    virtual uint32_t read_unsync_events(void* buf, uint32_t max_count,
                                        uint8_t* approx_out = nullptr) = 0;

    /// Advance event sync position by count records
    virtual void advance_event_sync(uint32_t count) = 0;

    /// Flush RAM buffers to flash (called on disconnect to preserve offline data)
    virtual void on_disconnect_flush() {}

    /// Persist sync position to NVS (called when backfill completes)
    virtual void save_sync_position() {}
};

} // namespace modesp
