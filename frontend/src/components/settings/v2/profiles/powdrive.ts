/**
 * Powdrive / Deye profile — grounded in POWDRIVE_SCHEMA
 * (system_b/device_server/settings_schema.py, 76 fields across 7 groups).
 *
 * Home cards (4): strategy (solar_priority), reserve, gridCharging, gridExport.
 * Hub groups: identity, currentLimits, voltageThresholds, equalization,
 * inverter, generator, schedule, smartLoad, protection, installer.
 *
 * TOU schedule (6 programs × 5 fields) is modelled here as a flat "fields"
 * section rather than the reference's 6-window grid — a proper window UI
 * is deferred (see reference for the pattern when we come back to it).
 * Powdrive and Deye share this profile (same hardware family).
 */
import { createElement } from "react";
import {
  BatteryCharging,
  Zap,
  PlugZap,
  Upload,
  Sun,
  Shield,
  Clock,
  Sliders,
  AlertTriangle,
  Cpu,
  Flame,
} from "lucide-react";
import type { DeviceProfile } from "./types";

const zone = (from: number, to: number, color: string) => ({ from, to, color });
const RED = "#f43f5e";
const AMBER = "#f59e0b";
const GREEN = "#10b981";
const BLUE = "#3b82f6";
const GRAY = "#a1a1aa";

// Prog fields expand to 30 flat fields for the schedule group.
const progFields = (prop: string, label: string, unit: string, step = 1) =>
  [1, 2, 3, 4, 5, 6].map((i) => ({
    key: `prog${i}_${prop}`,
    label: `Prog ${i} — ${label}`,
    type: "number" as const,
    unit,
    step,
  }));

export const powdriveProfile: DeviceProfile = {
  id: "powdrive",
  name: "Powdrive Hybrid",
  sourceNote: "Grounded in POWDRIVE_SCHEMA + powdrive_registers.json + Sunsynk V1.18 protocol",

  strategies: [
    { id: "2", label: "Battery First", icon: BatteryCharging, blurb: "Charge battery before covering load or exporting" },
    { id: "3", label: "Load First", icon: Sun, blurb: "Cover home load directly from solar first" },
  ],
  // Register 141, bits 0-1: 2 = battery first, 3 = load first.
  strategyIdFromValue: (raw) => String(Number(raw) & 3),
  strategyPreview: {
    "2": "Solar power charges your battery first; only once it's satisfied does the system cover home load or export.",
    "3": "Solar power covers your home's load first; the battery only charges from whatever is left over.",
  },

  sections: {
    /* ===================================================================
       HOME CARDS
       =================================================================== */
    reserve: {
      kind: "slider",
      icon: createElement(BatteryCharging, { className: "w-5 h-5" }),
      title: "Battery backup reserve",
      description: "Keep some battery in reserve for grid outages",
      fields: [
        {
          key: "battery_shutdown_capacity_pct",
          label: "Shutdown SOC (reserve floor)",
          min: 0,
          max: 30,
          unit: "%",
          zones: [zone(0, 10, RED), zone(10, 20, AMBER), zone(20, 30, GREEN)],
        },
        {
          key: "battery_restart_capacity_pct",
          label: "Restart discharging at",
          min: 0,
          max: 50,
          unit: "%",
          minFrom: { key: "battery_shutdown_capacity_pct", offset: 5 },
          zones: [zone(0, 50, GREEN)],
        },
      ],
      preview: (v) =>
        `Battery is protected below ${v.battery_shutdown_capacity_pct}% and resumes discharging above ${v.battery_restart_capacity_pct}%.`,
    },

    gridCharging: {
      kind: "slider",
      icon: createElement(PlugZap, { className: "w-5 h-5" }),
      title: "Grid charging",
      description: "How grid electricity charges your battery",
      fields: [
        {
          key: "grid_charge_battery_current_a",
          label: "Max charging current",
          min: 0,
          max: 120,
          unit: " A",
          formatValue: (v) => `${v} A`,
          zones: [zone(0, 20, GRAY), zone(20, 60, GREEN), zone(60, 100, AMBER), zone(100, 120, RED)],
        },
        {
          key: "grid_charging_start_capacity_pct",
          label: "Start when battery below (SOC)",
          min: 0,
          max: 100,
          unit: "%",
          zones: [zone(0, 100, BLUE)],
        },
      ],
      preview: (v) =>
        `When grid charging is allowed, it starts below ${v.grid_charging_start_capacity_pct}% and uses up to ${v.grid_charge_battery_current_a} A.`,
    },

    gridExport: {
      kind: "slider",
      icon: createElement(Upload, { className: "w-5 h-5" }),
      title: "Grid export",
      description: "Sell excess solar back to the grid",
      fields: [
        { key: "solar_sell", type: "toggle", label: "Feed solar to grid" },
        {
          key: "max_export_power_w",
          label: "Maximum export power",
          min: 0,
          max: 20000,
          step: 100,
          unit: " W",
          formatValue: (v) => `${v.toLocaleString()} W`,
        },
        {
          key: "zero_export_power_w",
          label: "Zero-export headroom",
          min: 0,
          max: 500,
          step: 10,
          unit: " W",
          alwaysVisible: true,
          zones: [zone(0, 500, GRAY)],
        },
      ],
      preview: (v) =>
        v.solar_sell
          ? `Your inverter will sell up to ${(v.max_export_power_w as number).toLocaleString()} W to the grid.`
          : `Solar will not be sold to the grid — export held near ${(v.zero_export_power_w as number).toLocaleString()} W.`,
    },

    /* ===================================================================
       HUB GROUPS
       =================================================================== */
    identity: {
      kind: "fields",
      tier: "default",
      icon: createElement(BatteryCharging, { className: "w-5 h-5" }),
      title: "Battery selection",
      description: "Chemistry, brand, and capacity.",
      fields: [
        { key: "battery_capacity_ah", label: "Battery capacity", type: "number", unit: "Ah", step: 1 },
        {
          key: "battery_type",
          label: "Battery type",
          type: "select",
          destructive: true,
          options: [
            { value: 0, label: "Lead-acid" },
            { value: 1, label: "Lithium" },
          ],
          description: "Must match the battery that is connected.",
        },
        {
          key: "battery_mode_source",
          label: "Battery is controlled by",
          type: "select",
          destructive: true,
          options: [
            { value: 0, label: "Voltage" },
            { value: 1, label: "Capacity (%)" },
            { value: 2, label: "No battery" },
          ],
          description: "Decides whether the voltage or the percentage limits are used.",
        },
        {
          key: "lithium_battery_type",
          label: "Lithium battery brand",
          type: "select",
          destructive: true,
          options: [
            { value: 0, label: "Pylon / Solax / general CAN" },
            { value: 1, label: "Tianbangda RS485 Modbus" },
            { value: 2, label: "KOK" },
            { value: 3, label: "Keith" },
            { value: 4, label: "Topai" },
            { value: 5, label: "Pylon RS485" },
            { value: 6, label: "Jielisi RS485" },
            { value: 7, label: "Sunwoda RS485" },
            { value: 8, label: "Xinruineng RS485" },
            { value: 9, label: "Tianbangda RS485" },
            { value: 10, label: "Shenggao CAN" },
          ],
        },
      ],
    },

    currentLimits: {
      kind: "fields",
      tier: "default",
      icon: createElement(Zap, { className: "w-5 h-5" }),
      title: "Current limits",
      description: "How fast the inverter is allowed to charge or discharge.",
      fields: [
        { key: "battery_max_charge_current_a", label: "Max charge current", type: "number", unit: "A", step: 1 },
        { key: "battery_max_discharge_current_a", label: "Max discharge current", type: "number", unit: "A", step: 1 },
      ],
    },

    voltageThresholds: {
      kind: "fields",
      tier: "default",
      icon: createElement(Sliders, { className: "w-5 h-5" }),
      title: "Voltage thresholds",
      description: "Voltage floors and ceilings for charge/discharge decisions.",
      fields: [
        { key: "battery_absorption_voltage_v", label: "Absorption voltage", type: "number", unit: "V", step: 0.1 },
        { key: "battery_floating_voltage_v", label: "Float voltage", type: "number", unit: "V", step: 0.1 },
        { key: "battery_low_voltage_v", label: "Low-battery alarm", type: "number", unit: "V", step: 0.1 },
        {
          key: "battery_shutdown_voltage_v",
          label: "Shutdown voltage",
          type: "number",
          unit: "V",
          step: 0.1,
          description: "Battery voltage at which inverter shuts down",
        },
        { key: "battery_restart_voltage_v", label: "Restart voltage", type: "number", unit: "V", step: 0.1 },
        { key: "battery_low_capacity_pct", label: "Low-battery alarm SOC", type: "number", unit: "%", step: 1 },
      ],
    },

    equalization: {
      kind: "fields",
      tier: "default",
      icon: createElement(Zap, { className: "w-5 h-5" }),
      title: "Equalization",
      description: "Periodic higher-voltage charge used by lead-acid banks. Ignore for lithium.",
      fields: [
        { key: "battery_equalization_voltage_v", label: "Equalization voltage", type: "number", unit: "V", step: 0.1 },
        { key: "battery_equalization_day_cycle", label: "Cycle interval", type: "number", unit: "days", step: 1 },
        { key: "battery_equalization_time", label: "Duration", type: "number", unit: "h", step: 0.5 },
      ],
    },

    chargerAdvanced: {
      kind: "fields",
      tier: "default",
      icon: createElement(PlugZap, { className: "w-5 h-5" }),
      title: "Grid charge — voltage mode",
      description: "Only used when battery control is voltage-based (not SOC).",
      fields: [
        { key: "grid_charging_start_voltage_v", label: "Grid charge start voltage", type: "number", unit: "V", step: 0.1 },
      ],
    },

    inverter: {
      kind: "fields",
      tier: "default",
      icon: createElement(Cpu, { className: "w-5 h-5" }),
      title: "Peak shaving",
      description: "Cap on how much power the inverter draws from grid or generator.",
      fields: [
        {
          key: "gen_peak_shaving_enable",
          label: "Limit generator power",
          type: "select",
          options: [
            { value: 2, label: "Off" },
            { value: 3, label: "On" },
          ],
        },
        { key: "gen_peak_shaving_power_w", label: "Generator power limit", type: "number", unit: "W", step: 100 },
        {
          key: "grid_peak_shaving_enable",
          label: "Limit grid power",
          type: "select",
          options: [
            { value: 2, label: "Off" },
            { value: 3, label: "On" },
          ],
        },
        { key: "grid_peak_shaving_power_w", label: "Grid power limit", type: "number", unit: "W", step: 100 },
      ],
    },

    generator: {
      kind: "fields",
      tier: "default",
      icon: createElement(Flame, { className: "w-5 h-5" }),
      title: "Generator",
      description: "Optional backup generator behavior.",
      fields: [
        { key: "generator_charge_enabled", label: "Generator charges battery", type: "toggle" },
        {
          key: "generator_port_usage",
          label: "Generator port role",
          type: "select",
          options: [
            { value: 0, label: "Generator" },
            { value: 1, label: "Smart load" },
            { value: 2, label: "Micro inverter" },
          ],
        },
        { key: "generator_max_run_time_h", label: "Max run time", type: "number", unit: "h", step: 1 },
        { key: "generator_down_time_h", label: "Min off time", type: "number", unit: "h", step: 1 },
        { key: "generator_charging_start_voltage_v", label: "Charge start voltage", type: "number", unit: "V", step: 0.1 },
        { key: "generator_charging_start_capacity_pct", label: "Charge start SOC", type: "number", unit: "%", step: 1 },
        { key: "generator_charge_battery_current_a", label: "Charge current", type: "number", unit: "A", step: 1 },
        {
          key: "generator_connected_to_grid_input",
          label: "Generator on grid input",
          type: "toggle",
          description: "Generator is wired into the AC-input (grid) port",
        },
      ],
    },

    schedule: {
      kind: "fields",
      tier: "default",
      icon: createElement(Clock, { className: "w-5 h-5" }),
      title: "TOU schedule (6 programs)",
      description: "Time-of-Use windows for charging and discharging. Values map to Powdrive Prog 1–6 registers.",
      fields: [
        { key: "tou_weekdays", label: "Active days", type: "weekdays" as const },
        ...[1, 2, 3, 4, 5, 6].map((i) => ({
          key: `prog${i}_time`,
          label: `Prog ${i} — start time`,
          type: "time" as const,
        })),
        ...progFields("power_w", "power", "W", 100),
        ...progFields("voltage_v", "battery voltage", "V", 0.1),
        ...progFields("capacity_pct", "battery level", "%"),
        ...[1, 2, 3, 4, 5, 6].map((i) => ({
          key: `prog${i}_charge_mode`,
          label: `Prog ${i} — charge mode`,
          type: "select" as const,
          options: [
            { value: 0, label: "No grid or generator charging" },
            { value: 1, label: "Grid charging" },
            { value: 2, label: "Generator charging" },
            { value: 3, label: "Grid and generator charging" },
          ],
        })),
      ],
    },

    smartLoad: {
      kind: "fields",
      tier: "default",
      icon: createElement(PlugZap, { className: "w-5 h-5" }),
      title: "Smart load",
      description: "Optional load circuit switched by battery level.",
      fields: [
        { key: "smartload_off_voltage_v", label: "Turn off below voltage", type: "number", unit: "V", step: 0.1 },
        { key: "smartload_off_capacity_pct", label: "Turn off below SOC", type: "number", unit: "%", step: 1 },
        { key: "smartload_on_voltage_v", label: "Turn on above voltage", type: "number", unit: "V", step: 0.1 },
        { key: "smartload_on_capacity_pct", label: "Turn on above SOC", type: "number", unit: "%", step: 1 },
        {
          key: "smartload_on_grid_always_on",
          label: "Always on while the grid is available",
          type: "select",
          options: [
            { value: 2, label: "Off" },
            { value: 3, label: "On" },
          ],
        },
      ],
    },

    protection: {
      kind: "fields",
      tier: "default",
      icon: createElement(Shield, { className: "w-5 h-5" }),
      title: "Protection",
      description: "Fault detection and auto-recovery behavior.",
      fields: [
        {
          key: "solar_arc_fault_mode",
          label: "Solar arc-fault detection",
          type: "select",
          options: [
            { value: 0, label: "Close" },
            { value: 1, label: "Open" },
          ],
        },
      ],
    },

    installer: {
      kind: "fields",
      tier: "installer",
      icon: createElement(AlertTriangle, { className: "w-5 h-5" }),
      title: "Installer settings",
      description: "Grid-code compliance thresholds and export-limit metering config.",
      fields: [
        {
          key: "grid_standard",
          label: "Grid standard",
          type: "select",
          destructive: true,
          options: [
            { value: 0, label: "General standard" },
            { value: 1, label: "UL1741 & IEEE1547" },
            { value: 2, label: "CPUC Rule 21" },
            { value: 3, label: "SRD-UL1741" },
          ],
          description: "Grid connection standard. Inverter may restart when changed.",
        },
        {
          key: "grid_type_setting",
          label: "Grid phase",
          type: "select",
          options: [
            { value: 0, label: "Single-phase 220/230/240 V" },
            { value: 1, label: "Split-phase 120/240 V" },
            { value: 2, label: "Three-phase 208 V" },
            { value: 3, label: "Single-phase 120 V" },
          ],
        },
        {
          key: "grid_phase_sequence",
          label: "Phase sequence",
          type: "select",
          options: [
            { value: 0, label: "0 / 120 / 240" },
            { value: 1, label: "0 / 240 / 120" },
          ],
        },
        {
          key: "limit_control_function",
          label: "What may be exported",
          type: "select",
          options: [
            { value: 0, label: "Selling allowed" },
            { value: 1, label: "Nothing beyond the backup load" },
            { value: 2, label: "Nothing beyond the home (CT)" },
          ],
        },
        {
          key: "external_ct_direction",
          label: "CT clamp direction",
          type: "number",
          description: "Raw register value. Its meaning is still being confirmed.",
        },
        {
          key: "microinverter_export_cutoff",
          label: "Micro-inverter export cutoff",
          type: "select",
          options: [
            { value: 2, label: "Off" },
            { value: 3, label: "On" },
          ],
        },
        { key: "grid_voltage_high_v", label: "Disconnect above grid voltage", type: "number", unit: "V", step: 0.1, destructive: true },
        { key: "grid_voltage_low_v", label: "Disconnect below grid voltage", type: "number", unit: "V", step: 0.1, destructive: true },
        { key: "grid_frequency_high_hz", label: "Disconnect above grid frequency", type: "number", unit: "Hz", step: 0.01, destructive: true },
        { key: "grid_frequency_low_hz", label: "Disconnect below grid frequency", type: "number", unit: "Hz", step: 0.01, destructive: true },
        { key: "max_solar_sell_power_w", label: "Max solar sell power", type: "number", unit: "W", step: 100 },
        { key: "tou_selling", label: "TOU selling", type: "toggle" },
        {
          key: "ac_charge_battery",
          label: "Grid charging allowed",
          type: "number",
          description: "Raw register value. Its meaning is still being confirmed.",
        },
      ],
    },
  },

  homeCardIds: ["strategy", "reserve", "gridCharging", "gridExport"],
  hubGroupIds: [
    "identity",
    "currentLimits",
    "voltageThresholds",
    "equalization",
    "chargerAdvanced",
    "inverter",
    "generator",
    "schedule",
    "smartLoad",
    "protection",
    "installer",
  ],

  defaults: {
    strategy: "3",
    reserve: { battery_shutdown_capacity_pct: 20, battery_restart_capacity_pct: 30 },
    gridCharging: {
      grid_charge_battery_current_a: 50,
      grid_charging_start_capacity_pct: 20,
    },
    gridExport: { solar_sell: true, max_export_power_w: 8000, zero_export_power_w: 20 },
    identity: {
      battery_capacity_ah: 280,
      battery_mode_source: 1,
      lithium_battery_type: 0,
    },
    currentLimits: { battery_max_charge_current_a: 100, battery_max_discharge_current_a: 100 },
    voltageThresholds: {
      battery_floating_voltage_v: 53.6,
      battery_low_voltage_v: 47.0,
      battery_shutdown_voltage_v: 44.0,
      battery_restart_voltage_v: 50.0,
      battery_low_capacity_pct: 20,
    },
    equalization: {
      battery_equalization_voltage_v: 55.0,
      battery_equalization_day_cycle: 30,
      battery_equalization_time: 1,
    },
    chargerAdvanced: { grid_charging_start_voltage_v: 48.0 },
    inverter: { gen_peak_shaving_power_w: 8000, grid_peak_shaving_power_w: 8000 },
    generator: {
      generator_charge_enabled: false,
      generator_port_usage: 0,
      generator_max_run_time_h: 12,
      generator_down_time_h: 1,
      generator_charging_start_voltage_v: 48.0,
      generator_charging_start_capacity_pct: 20,
      generator_charge_battery_current_a: 40,
      generator_connected_to_grid_input: false,
    },
    schedule: Object.fromEntries(
      [1, 2, 3, 4, 5, 6].flatMap((i) => [
        [`prog${i}_time`, i * 400],
        [`prog${i}_power_w`, 3000],
        [`prog${i}_voltage_v`, 52.0],
        [`prog${i}_capacity_pct`, 80],
        [`prog${i}_charge_mode`, 0],
      ]),
    ),
    smartLoad: {
      smartload_off_voltage_v: 47.0,
      smartload_off_capacity_pct: 20,
      smartload_on_voltage_v: 53.0,
      smartload_on_capacity_pct: 60,
    },
    protection: { solar_arc_fault_mode: 1 },
    installer: {
      grid_standard: 0,
      grid_type_setting: 0,
      grid_phase_sequence: 0,
      limit_control_function: 0,
      max_solar_sell_power_w: 8000,
      tou_selling: false,
    },
  },
};
