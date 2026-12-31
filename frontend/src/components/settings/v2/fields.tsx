/**
 * Field renderers used inside FieldsHomeCard and GroupDetailScreen.
 *
 * SchemaField dispatches on FlatField.type → NumberField / SelectField /
 * ToggleField / TimeField.  FieldRow wraps a single field's label + control
 * with optional register-address chip, destructive badge, and help popover.
 *
 * Ported from D:\Downloads\solar-inverter-settings.html (SchemaField et al.),
 * adapted to TypeScript and the app's existing lucide-react icon set.
 */
import type { FlatField, SelectOption } from "./profiles/types";
import { FieldHelpPopover } from "./primitives";
import { clockFromHhmm, formatValue, WEEKDAYS, type Owner } from "./settingValue";

/* ------------------------------------------------------------------ */
/* Individual controls                                                 */
/* ------------------------------------------------------------------ */

export function NumberField({
  value,
  onChange,
  step = 1,
  suffix,
  disabled,
}: {
  value: number;
  onChange: (v: number) => void;
  step?: number;
  suffix?: string;
  disabled?: boolean;
}) {
  return (
    <div className="flex items-center gap-1">
      <input
        type="number"
        value={value}
        step={step}
        disabled={disabled}
        onChange={(e) => onChange(parseFloat(e.target.value))}
        className="w-28 text-right rounded-md border border-zinc-300 dark:border-zinc-700 bg-transparent px-2 py-2 text-base font-mono tabular-nums focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-600 disabled:opacity-50"
      />
      {suffix && <span className="text-[12px] text-zinc-400 w-8">{suffix}</span>}
    </div>
  );
}

export function SelectField({
  value,
  onChange,
  options,
  disabled,
}: {
  value: string | number;
  onChange: (v: string | number) => void;
  options: SelectOption[];
  disabled?: boolean;
}) {
  return (
    <select
      value={value}
      disabled={disabled}
      onChange={(e) =>
        onChange(options.find((o) => String(o.value) === e.target.value)?.value ?? e.target.value)
      }
      className="rounded-md border border-zinc-300 dark:border-zinc-700 bg-transparent px-2 py-2 text-base max-w-[14rem] focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-600 disabled:opacity-50"
    >
      {/* A value we have no name for is shown as it is, never as the first option */}
      {!options.some((o) => o.value === value) && (
        <option value={value}>Unknown ({String(value)})</option>
      )}
      {options.map((o) => (
        <option key={o.value} value={o.value}>
          {o.label}
        </option>
      ))}
    </select>
  );
}

export function ToggleField({
  checked,
  onChange,
  disabled,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      disabled={disabled}
      onClick={() => !disabled && onChange(!checked)}
      className={`relative w-9 h-5 rounded-full transition-colors ${
        checked ? "bg-blue-600" : "bg-zinc-300 dark:bg-zinc-700"
      } ${disabled ? "opacity-50 cursor-not-allowed" : ""}`}
    >
      <span
        className={`absolute top-0.5 left-0.5 w-4 h-4 rounded-full bg-white shadow transition-transform ${
          checked ? "translate-x-4" : "translate-x-0"
        }`}
      />
    </button>
  );
}

export function TimeField({
  value,
  onChange,
  disabled,
}: {
  value: string;
  onChange: (v: string) => void;
  disabled?: boolean;
}) {
  return (
    <input
      type="time"
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
      className="rounded-md border border-zinc-300 dark:border-zinc-700 bg-transparent px-2 py-2 text-base font-mono focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-600 disabled:opacity-50"
    />
  );
}

/** Seven day buttons; bit 0 of the value is Monday. */
export function WeekdaysField({
  value,
  onChange,
  disabled,
}: {
  value: number;
  onChange: (v: number) => void;
  disabled?: boolean;
}) {
  return (
    <div className="flex flex-wrap gap-1" role="group" aria-label="Active days">
      {WEEKDAYS.map((day, i) => {
        const on = (value & (1 << i)) !== 0;
        return (
          <button
            key={day}
            type="button"
            aria-pressed={on}
            disabled={disabled}
            onClick={() => onChange(value ^ (1 << i))}
            className={`min-w-[42px] rounded-md border px-1.5 py-2 text-[13px] focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-600 disabled:opacity-50 ${
              on
                ? "bg-blue-600 border-blue-600 text-white"
                : "border-zinc-300 dark:border-zinc-700 text-zinc-600 dark:text-zinc-300"
            }`}
          >
            {day}
          </button>
        );
      })}
    </div>
  );
}

const OWNER_CLASS: Record<Owner["kind"], string> = {
  user: "text-blue-700 dark:text-blue-300",
  goal: "text-emerald-700 dark:text-emerald-400",
  device: "text-amber-700 dark:text-amber-400",
  none: "text-zinc-500 dark:text-zinc-400",
};

/* ------------------------------------------------------------------ */
/* Row wrapper                                                         */
/* ------------------------------------------------------------------ */

export function FieldRow({
  label,
  destructive,
  reg,
  description,
  owner,
  children,
}: {
  label: string;
  destructive?: boolean;
  reg?: string;
  description?: string;
  owner?: Owner;
  children: React.ReactNode;
}) {
  return (
    <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-3 py-3 border-b border-zinc-100 dark:border-zinc-800 last:border-b-0">
      <div className="min-w-0">
      <span className="text-[13.5px] text-zinc-700 dark:text-zinc-300 flex items-center gap-1.5 flex-wrap">
        <span>{label}</span>
        {description && <FieldHelpPopover description={description} />}
        {reg && (
          <span className="font-mono text-[10px] text-zinc-400 dark:text-zinc-500">
            {reg}
          </span>
        )}
        {destructive && (
          <span className="text-[10px] font-semibold uppercase tracking-wide bg-rose-100 dark:bg-rose-950/50 text-rose-600 dark:text-rose-400 rounded px-1.5 py-0.5">
            Destructive
          </span>
        )}
      </span>
        {owner && (
          <p className={`mt-0.5 text-[12px] ${OWNER_CLASS[owner.kind]}`}>
            {owner.text}
            {owner.detail && (
              <span className="text-zinc-500 dark:text-zinc-400">. {owner.detail}</span>
            )}
          </p>
        )}
      </div>
      {children}
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Dispatcher                                                          */
/* ------------------------------------------------------------------ */

/** On/off in the form the device reports it: 1/0 for registers, true/false
 *  for Voltronic flags.  Otherwise switching on and off again looks changed. */
export function sameKind(current: any, on: boolean): boolean | number {
  return typeof current === "number" ? Number(on) : on;
}

export function SchemaField({
  field,
  value,
  onChange,
  requestConfirm,
  disabled,
  locked,
  owner,
}: {
  field: FlatField;
  value: any;
  onChange: (v: any) => void;
  requestConfirm: (label: string, apply: () => void) => void;
  disabled?: boolean;
  /** The server reports this setting as read-only for now. */
  locked?: boolean;
  /** Who decided the value the inverter has now. */
  owner?: Owner;
}) {
  // Destructive fields go through the confirm modal — matches the memory's
  // established "type serial to confirm" pattern.
  const commit = (v: any) => {
    if (field.destructive) requestConfirm(field.label, () => onChange(v));
    else onChange(v);
  };

  let control: React.ReactNode;
  if (value === undefined || value === null) {
    control = <span className="text-[13px] text-zinc-400 dark:text-zinc-500">Not read</span>;
  } else if (locked) {
    control = (
      <span className="text-[13px] text-zinc-600 dark:text-zinc-300">
        {formatValue(field, value)}
        <span className="ml-2 text-zinc-500 dark:text-zinc-400">Read-only for now</span>
      </span>
    );
  } else if (field.type === "number") {
    control = (
      <NumberField
        value={value}
        step={field.step || 1}
        suffix={field.unit}
        onChange={commit}
        disabled={disabled}
      />
    );
  } else if (field.type === "select") {
    control = (
      <SelectField
        value={value}
        options={field.options || []}
        onChange={commit}
        disabled={disabled}
      />
    );
  } else if (field.type === "toggle") {
    control = <ToggleField checked={!!value} onChange={(on) => commit(sameKind(value, on))} disabled={disabled} />;
  } else if (field.type === "weekdays") {
    control = <WeekdaysField value={Number(value)} onChange={commit} disabled={disabled} />;
  } else if (field.type === "time") {
    control = (
      <TimeField
        value={clockFromHhmm(value)}
        // An incomplete time arrives as "" and is not a change
        onChange={(v) => v && commit(Number(v.replace(":", "")))}
        disabled={disabled}
      />
    );
  }

  return (
    <FieldRow
      label={field.label}
      destructive={field.destructive}
      reg={field.reg}
      description={field.description}
      owner={owner}
    >
      {control}
    </FieldRow>
  );
}
