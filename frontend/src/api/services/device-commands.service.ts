/**
 * Device Commands API Service
 *
 * Provides methods for sending commands to physical devices and querying their current settings.
 */

import apiClient from '../client';

// ============== Types ==============

export interface QuerySettingsRequest {
  setting_keys?: string[];
}

export interface QuerySettingsResponse {
  command_id: string;
  status: string;
  settings?: Record<string, any>;
  message?: string;
}

export interface UpdateSettingsRequest {
  settings: Record<string, any>;
  apply_immediately?: boolean;
}

export interface UpdateSettingsResponse {
  command_id: string;
  status: string;
  message: string;
}

export interface CommandStatusResponse {
  command_id: string;
  status: string; // pending, sent, acknowledged, completed, failed, timeout
  progress?: number; // 0-100
  result?: Record<string, any>;
  error?: string;
  created_at: string;
  updated_at?: string;
}

export interface SettingAuthor {
  source: 'user' | 'goal';
  /** The person, or the name of the goal */
  name?: string | null;
  is_me: boolean;
  reason?: string | null;
}

export interface SettingChange {
  key: string;
  previous?: any;
  requested?: any;
  /** Read back from the inverter */
  value?: any;
  status: 'saved' | 'rejected' | 'not_confirmed' | 'not_written' | 'rolled_back';
  error?: string | null;
}

export interface SettingSave {
  id: string;
  at: string;
  author: SettingAuthor;
  changes: SettingChange[];
}

export interface SettingLastWrite {
  at: string;
  author: SettingAuthor;
  value: any;
  confirmed: boolean;
}

export interface SettingChangesResponse {
  saves: SettingSave[];
  has_more: boolean;
  /** Per setting; only on the first page */
  last_writes: Record<string, SettingLastWrite>;
}

export type GoalId = 'self' | 'sell' | 'care';
/** What a person asks for just for today */
export type TodayId = 'full' | 'nogrid' | 'away' | 'pause' | 'safe';

export interface InverterName {
  id: string;
  name: string;
  serial_number: string;
}

/** What is sent to one inverter of a plan, and the values before it */
export interface InverterPart {
  changes: Record<string, any>;
  previous: Record<string, any>;
}

export interface GoalState {
  goal: GoalId | null;
  save_for_peak: boolean;
  /** Day of the suggestion period, from 1 */
  day: number | null;
  suggestion_days: number;
  goals: GoalId[];
  /** False: plans for this inverter type are suggestions only */
  can_send: boolean;
  /** Evening hours with the higher price; null when the tariff has none, missing from an older server */
  peak_hours?: [number, number] | null;
  /** Settings to read before asking for a plan */
  setting_keys: string[];
  /** The system sends the plans itself */
  automatic?: boolean;
  /** The days of suggestions and the test are done, so a person may switch that on */
  can_automate?: boolean;
  today?: TodayId | null;
  /** Set when this inverter shares its battery: all of them have one goal and one plan */
  shared?: { inverters: InverterName[]; battery_kwh: number | null } | null;
  /** Other inverters of the site that may be on the same battery */
  could_share?: InverterName[];
}

/** What is stored of a plan: hourly averages from 06:00, null for hours before the plan */
export interface DayPlan {
  start: number;
  load: (number | null)[];
  pv: (number | null)[];
  grid: (number | null)[];
  soc: (number | null)[];
  outages: [number, number][];
  steps: [number, number][];
  planned_at: string;
  headline: string;
  timeline: GoalPlan['timeline'];
  why: string[];
  notes: string[];
  today: TodayId | null;
  models?: { load: string; pv: string };
  spare?: number;
}

export interface DayFigures {
  own: number;
  load: number;
  pv: number;
  bought: number;
  low: number;
  demand: number | null;
}

export interface GoalDay {
  /** The day it started, at 06:00 */
  day: string;
  goal: GoalId;
  how: 'suggested' | 'approved' | 'automatic' | 'safe';
  events: { at: string; text: string; kind: 'info' | 'sent' | 'problem' | 'person' }[];
  plan: DayPlan;
  /** Only for the newest day */
  latest: DayPlan | null;
  /** null until the day is over */
  result: {
    /** False: too many readings are missing to compare */
    complete: boolean;
    soc: (number | null)[];
    load: (number | null)[];
    pv: (number | null)[];
    grid: (number | null)[];
    cuts: [number, number][];
    expected?: DayFigures;
    actual?: DayFigures;
    /** How far the prediction was off, in percent */
    off?: { load: number | null; pv: number | null };
    /** Own energy had the suggestion been sent */
    with_plan?: number | null;
  } | null;
}

/** Lists start with Monday, and with midnight */
export interface Learned {
  days: number;
  weekdays: number[];
  by_weekday: boolean;
  /** False: a typical home is used until there are 3 days */
  used: boolean;
  load_kw: number[][];
  assumed_kw: number[];
  pv_kwh: number;
  pv_low_kwh: number;
  cuts: { start: number; end: number; seen: number; of: number }[][];
  models: { load: string; pv: string };
  /** Error of each model on the last days, in percent */
  errors: { load?: Record<string, number>; pv?: Record<string, number> };
  spare: number;
}

export interface GoalFacts {
  self_sufficiency: number;
  bought_kwh: number;
  unused_kwh: number;
}

/** Highest average import over 30 minutes (MDI) of one bill. */
export interface BillDemand {
  /** First day of the bill */
  cycle_start: string;
  /** The value that counts: from the bill if corrected, else measured */
  kw: number | null;
  measured_kw: number | null;
  measured_at: string | null;
  /** Oldest reading that was looked at */
  measured_from: string | null;
  corrected: boolean;
}

export interface GoalPlan {
  goal: GoalId;
  goal_name: string;
  save_for_peak: boolean;
  today?: TodayId | null;
  planned_at: string;
  level: 'good' | 'warn' | 'bad';
  headline: string;
  battery_soc: number;
  now_lasts: string;
  weakest_at: string | null;
  timeline: { kind: string; start: string; end: string; title: string; text: string }[];
  facts: GoalFacts & { without: GoalFacts };
  demand: BillDemand & {
    today_kw: number;
    ceiling_kw: number;
    /** If the charging times ran at full speed; null when that makes no difference */
    full_speed_kw: number | null;
    limit_kw: number | null;
    text: string;
    earlier: BillDemand[];
  };
  /** Usual home use for each hour of today */
  usual: { weekday: string; by_weekday: boolean; load_kw: number[] };
  why: string[];
  notes: string[];
  changes: { group: string; text: string; by: 'goal' | 'site'; settings: Record<string, any>;
    /** On a shared battery: what each inverter gets */
    inverters?: { device_id: string; name: string; settings: Record<string, any> }[] }[];
  /** Groups the goal leaves alone, because a person or the inverter set them */
  fixed: { group: string; keys: string[]; by: 'user' | 'device' }[];
  reason: string;
}

// ============== Schema Types ==============

export interface SettingsSchemaField {
  key: string;
  label: string;
  type: "number" | "enum" | "bool";
  unit?: string;
  min?: number;
  max?: number;
  step?: number;
  scale?: number;
  options?: Record<string, string>;
  description?: string;
  writable?: boolean;
  destructive?: boolean;
}

export interface SettingsSchemaGroup {
  id: string;
  label: string;
  sign_note?: string;
  fields: SettingsSchemaField[];
}

export interface SettingsSchema {
  version: string;
  family: "powdrive" | "senergy" | "voltronic" | string;
  groups: SettingsSchemaGroup[];
}

// ============== API Service ==============

class DeviceCommandsService {
  /**
   * Fetch the settings schema for a given inverter protocol.
   * The schema defines each writable field's label, type, units, min/max, and enum options.
   */
  async getSettingsSchema(protocol: string): Promise<SettingsSchema> {
    const response = await apiClient.get<SettingsSchema>(
      `/devices/settings-schema/${encodeURIComponent(protocol)}`
    );
    return response.data;
  }

  /**
   * Query current settings from physical device
   */
  async querySettings(
    deviceId: string,
    settingKeys?: string[]
  ): Promise<QuerySettingsResponse> {
    const response = await apiClient.post<QuerySettingsResponse>(
      `/devices/${deviceId}/commands/query-settings`,
      { setting_keys: settingKeys }
    );
    return response.data;
  }

  /**
   * Update settings on physical device
   */
  async updateSettings(
    deviceId: string,
    settings: Record<string, any>,
    applyImmediately: boolean = true
  ): Promise<UpdateSettingsResponse> {
    const response = await apiClient.post<UpdateSettingsResponse>(
      `/devices/${deviceId}/commands/update-settings`,
      {
        settings,
        apply_immediately: applyImmediately,
      }
    );
    return response.data;
  }

  /**
   * Get command execution status
   */
  async getCommandStatus(
    deviceId: string,
    commandId: string
  ): Promise<CommandStatusResponse> {
    const response = await apiClient.get<CommandStatusResponse>(
      `/devices/${deviceId}/commands/${commandId}/status`
    );
    return response.data;
  }

  /**
   * Poll command status until completion or timeout
   */
  async waitForCommand(
    deviceId: string,
    commandId: string,
    timeoutMs: number = 30000,
    pollIntervalMs: number = 1000
  ): Promise<CommandStatusResponse> {
    const startTime = Date.now();
    let failedChecks = 0;

    while (Date.now() - startTime < timeoutMs) {
      try {
        const status = await this.getCommandStatus(deviceId, commandId);
        failedChecks = 0;

        if (['completed', 'failed', 'timeout'].includes(status.status)) {
          return status;
        }
      } catch (e) {
        // The command keeps running on the server, so one failed check says
        // nothing about it.  Give up only when checks fail three times in a row.
        failedChecks += 1;
        if (failedChecks >= 3) throw e;
      }

      // Wait before polling again
      await new Promise(resolve => setTimeout(resolve, pollIntervalMs));
    }

    throw new Error('Command timed out');
  }

  /**
   * Who or which goal changed which setting, newest first
   */
  async getSettingChanges(deviceId: string, offset = 0, limit = 20): Promise<SettingChangesResponse> {
    const response = await apiClient.get<SettingChangesResponse>(
      `/devices/${deviceId}/setting-changes`,
      { params: { limit, offset } }
    );
    return response.data;
  }

  async getGoal(deviceId: string): Promise<GoalState> {
    return (await apiClient.get<GoalState>(`/devices/${deviceId}/goal`)).data;
  }

  /** Choose a goal; sends nothing to the inverter */
  async chooseGoal(deviceId: string, goal: GoalId, saveForPeak: boolean): Promise<void> {
    await apiClient.put(`/devices/${deviceId}/goal`, { goal, save_for_peak: saveForPeak });
  }

  /** Plan the rest of today for a goal; sends nothing to the inverter */
  async previewGoal(
    deviceId: string,
    goal: GoalId,
    saveForPeak: boolean,
    settings: Record<string, any>,
    today?: TodayId,
    /** On a shared battery: the settings of every inverter, by id */
    inverters?: Record<string, Record<string, any>>
  ): Promise<GoalPlan> {
    const response = await apiClient.post<GoalPlan>(`/devices/${deviceId}/goal/preview`, {
      goal,
      save_for_peak: saveForPeak,
      ...(inverters ? { inverters } : { settings }),
      today,
    });
    return response.data;
  }

  /** Choose the goal of a plan and send these of its changes */
  async approveGoal(
    deviceId: string,
    plan: GoalPlan,
    /** One part, or on a shared battery the parts of every inverter, by id */
    send: InverterPart | { inverters: Record<string, InverterPart> }
  ): Promise<UpdateSettingsResponse & { inverters?: { device_id: string; command_id: string }[] }> {
    const response = await apiClient.post(`/devices/${deviceId}/goal/approve`, {
      goal: plan.goal,
      save_for_peak: plan.save_for_peak,
      ...send,
      reason: plan.reason,
      today: plan.today,
    });
    return response.data;
  }

  /** Say which other inverters are on the battery of this one; none ends the sharing. Sends nothing */
  async setSharedBattery(deviceId: string, others: string[], kwh: number | null): Promise<void> {
    await apiClient.put(`/devices/${deviceId}/shared-battery`, { inverters: others, battery_kwh: kwh });
  }

  /** Correct the highest demand from a bill; null returns to the measured value */
  async correctHighestDemand(deviceId: string, cycleStart: string, kw: number | null): Promise<void> {
    await apiClient.put(`/devices/${deviceId}/highest-demand`, { cycle_start: cycleStart, kw });
  }

  /** Automatic only: set what counts just for today. null ends it, in every mode */
  async setToday(deviceId: string, today: TodayId | null): Promise<void> {
    await apiClient.put(`/devices/${deviceId}/goal/today`, { today });
  }

  /** Let the system send the plans itself, or go back to suggestions */
  async setAutomatic(deviceId: string, automatic: boolean): Promise<void> {
    await apiClient.put(`/devices/${deviceId}/goal/automatic`, { automatic });
  }

  /** The plans of the past days and what really happened, newest first */
  async getGoalDays(deviceId: string): Promise<GoalDay[]> {
    return (await apiClient.get<GoalDay[]>(`/devices/${deviceId}/goal/days`)).data;
  }

  async getLearned(deviceId: string): Promise<Learned> {
    return (await apiClient.get<Learned>(`/devices/${deviceId}/goal/learned`)).data;
  }

  /** Let the goal decide about these settings again */
  async releaseToGoal(deviceId: string, group: string): Promise<void> {
    await apiClient.post(`/devices/${deviceId}/goal/release`, { group });
  }

  /**
   * List recent commands for device
   */
  async listCommands(
    deviceId: string,
    limit: number = 10
  ): Promise<CommandStatusResponse[]> {
    const response = await apiClient.get<CommandStatusResponse[]>(
      `/devices/${deviceId}/commands`,
      { params: { limit } }
    );
    return response.data;
  }

  /**
   * Reboot the ESP32 datalogger itself (NOT the connected inverter).
   *
   * Delivery path: System A creates a datalogger-scope command in System B's
   * queue; the ESP32 firmware polls GET /commands/pending/{id}?scope=datalogger
   * every ~30s and executes machine.reset() locally.  Expect the device to go
   * offline briefly after this returns success, then reconnect.
   *
   * The datalogger acks and reports success BEFORE resetting, so the returned
   * status transitions to 'completed' at reboot-arm time (~2s before actual
   * reset).  Watching device offline/online telemetry is the real confirmation.
   *
   * siteId/deviceSerial args kept for signature parity with other command
   * methods, but System A looks them up server-side from device_id — the args
   * are unused here.
   */
  async rebootDatalogger(
    deviceId: string,
    _siteId?: string,
    _deviceSerial?: string
  ): Promise<CommandStatusResponse> {
    // System A proxies to System B and handles auth / device lookup.
    const createResp = await apiClient.post<{ command_id: string; status: string }>(
      `/devices/${deviceId}/commands/reboot-datalogger`,
      {}
    );

    // Poll until the datalogger acks + reports.  Poll interval 5s vs firmware
    // poll cadence 30s means most polls will see 'pending' until the firmware
    // wakes.  Total timeout 90s = 3 firmware cycles, enough to survive one
    // missed poll.
    return this.waitForCommand(deviceId, createResp.data.command_id, 90000, 5000);
  }
}

export const deviceCommandsService = new DeviceCommandsService();
