/** Shows what will be sent to the inverter, before it is sent. */
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import type { DeviceProfile } from "./profiles/types";
import { findField, formatValue } from "./settingValue";

export function ReviewDialog({
  profile,
  changes,
  saved,
  inverters,
  intro,
  onCancel,
  onConfirm,
}: {
  profile: DeviceProfile;
  changes: Record<string, any>;
  saved: Record<string, any>;
  /** A plan for several inverters: what each of them gets, in place of changes and saved. */
  inverters?: { name: string; changes: Record<string, any>; saved: Record<string, any> }[];
  /** Why these are sent, when it is not a change the person typed in. */
  intro?: string;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const parts = (inverters ?? [{ name: "", changes, saved }]).filter((p) => Object.keys(p.changes).length > 0);
  const count = parts.reduce((n, p) => n + Object.keys(p.changes).length, 0);
  return (
    <AlertDialog open onOpenChange={(open) => !open && onCancel()}>
      <AlertDialogContent className="max-w-md">
        <AlertDialogHeader>
          <AlertDialogTitle>
            Send {count} {count === 1 ? "change" : "changes"} to {parts.length > 1 ? `${parts.length} inverters` : "the inverter"}?
          </AlertDialogTitle>
          <AlertDialogDescription>
            {intro} Only what is listed here is sent. Each value is read back to check it.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <div className="max-h-[50vh] overflow-y-auto">
          {parts.map((part) => (
            <section key={part.name} aria-label={part.name || undefined}>
              {part.name && <h3 className="pt-3 text-sm font-semibold">{part.name}</h3>}
              <ul className="divide-y divide-border">
                {Object.keys(part.changes).map((key) => {
                  const field = findField(profile, key)?.field;
                  return (
                    <li key={key} className="py-2.5 text-sm">
                      <p className="font-medium">{field?.label ?? key}</p>
                      <p className="text-muted-foreground tabular-nums">
                        {formatValue(field, part.saved[key])} <span aria-label="changes to">→</span>{" "}
                        <span className="font-semibold text-foreground">{formatValue(field, part.changes[key])}</span>
                      </p>
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
        </div>
        <AlertDialogFooter>
          <AlertDialogCancel>Go back</AlertDialogCancel>
          <AlertDialogAction onClick={onConfirm}>Send to {parts.length > 1 ? "the inverters" : "inverter"}</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
