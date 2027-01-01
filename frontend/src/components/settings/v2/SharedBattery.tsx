/** Which inverters are on the same battery. They get one goal and one plan. */
import { useState } from "react";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import type { GoalState } from "@/api/services/device-commands.service";
import { Button } from "./primitives";

const MUTED = "text-zinc-600 dark:text-zinc-300";

export function SharedBattery({
  deviceId,
  state,
  readOnly,
  busy,
  onChange,
}: {
  deviceId: string;
  state: GoalState;
  readOnly?: boolean;
  busy: boolean;
  onChange: (others: string[], kwh: number | null) => void;
}) {
  const [open, setOpen] = useState(false);
  const { shared, could_share: options = [] } = state;
  if (!shared && (options.length === 0 || readOnly)) return null;
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-zinc-200 dark:border-zinc-700 px-4 py-3 text-[13.5px]">
      <p className="min-w-0 flex-1 basis-60 break-words">
        {shared ? (
          <>
            <span className="font-semibold">
              {shared.inverters.length} inverters share one battery{shared.battery_kwh ? ` of ${shared.battery_kwh} kWh` : ""}.
            </span>{" "}
            <span className={MUTED}>
              {shared.inverters.map((i) => i.name).join(", ")}. They have one goal and one plan.
            </span>
          </>
        ) : (
          <>
            <span className="font-semibold">Is this battery also connected to another inverter?</span>{" "}
            <span className={MUTED}>Then they need one plan together. Without that, the battery is counted more than once.</span>
          </>
        )}
      </p>
      {!readOnly && (
        <Button variant="outline" onClick={() => setOpen(true)} disabled={busy}>
          {shared ? "Change shared battery" : "Set up a shared battery"}
        </Button>
      )}
      {open && (
        <Ask
          deviceId={deviceId}
          state={state}
          onCancel={() => setOpen(false)}
          onSave={(others, kwh) => {
            setOpen(false);
            onChange(others, kwh);
          }}
        />
      )}
    </div>
  );
}

function Ask({
  deviceId,
  state,
  onCancel,
  onSave,
}: {
  deviceId: string;
  state: GoalState;
  onCancel: () => void;
  onSave: (others: string[], kwh: number | null) => void;
}) {
  const { shared, could_share: options = [] } = state;
  const before = (shared?.inverters ?? []).map((i) => i.id).filter((id) => id !== deviceId);
  const [chosen, setChosen] = useState<string[]>(before);
  const [size, setSize] = useState(shared?.battery_kwh ? String(shared.battery_kwh) : "");
  const kwh = Number(size.replace(",", "."));
  const sizeOk = kwh >= 0.5 && kwh <= 10_000;
  const others = chosen.length !== before.length || chosen.some((id) => !before.includes(id));
  const ready = chosen.length ? sizeOk : before.length > 0;
  return (
    <AlertDialog open onOpenChange={(o) => !o && onCancel()}>
      <AlertDialogContent className="max-h-[90dvh] max-w-md overflow-y-auto">
        <AlertDialogHeader>
          <AlertDialogTitle>Which inverters share this battery?</AlertDialogTitle>
          <AlertDialogDescription>
            Tick every other inverter that is connected to the same battery. Nothing is sent to the inverters.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <form
          className="flex flex-col gap-4 text-sm"
          onSubmit={(e) => {
            e.preventDefault();
            if (ready) onSave(chosen, chosen.length ? kwh : null);
          }}
        >
          <fieldset className="flex flex-col">
            <legend className="sr-only">Other inverters on this battery</legend>
            {options.map((i) => (
              <label key={i.id} className="flex min-h-[44px] items-center gap-3 border-b border-border py-2 last:border-0">
                <input
                  type="checkbox"
                  className="h-5 w-5 shrink-0 accent-blue-600"
                  checked={chosen.includes(i.id)}
                  onChange={(e) => setChosen(e.target.checked ? [...chosen, i.id] : chosen.filter((id) => id !== i.id))}
                />
                <span className="min-w-0 break-words">
                  <span className="block font-medium">{i.name}</span>
                  <span className="block text-[13px] text-muted-foreground">{i.serial_number}</span>
                </span>
              </label>
            ))}
          </fieldset>
          {chosen.length > 0 && (
            <label className="flex flex-col gap-1.5 font-medium">
              Size of the whole battery, in kWh
              <input
                inputMode="decimal"
                value={size}
                onChange={(e) => setSize(e.target.value)}
                aria-invalid={size !== "" && !sizeOk}
                className="min-h-[44px] rounded-lg border border-input bg-background px-3 text-base"
              />
              <span className="text-[13px] font-normal text-muted-foreground">
                Add up all battery packs that are connected together.
              </span>
            </label>
          )}
          {others && state.goal && (
            <p className="rounded-lg bg-amber-50 dark:bg-amber-950/40 px-3 py-2">
              The goal is chosen again after this, and its {state.suggestion_days} days of suggestions start again.
            </p>
          )}
          <AlertDialogFooter>
            <AlertDialogCancel type="button">Cancel</AlertDialogCancel>
            <Button type="submit" disabled={!ready}>Save</Button>
          </AlertDialogFooter>
        </form>
      </AlertDialogContent>
    </AlertDialog>
  );
}
