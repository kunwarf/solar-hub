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
  intro,
  onCancel,
  onConfirm,
}: {
  profile: DeviceProfile;
  changes: Record<string, any>;
  saved: Record<string, any>;
  /** Why these are sent, when it is not a change the person typed in. */
  intro?: string;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const keys = Object.keys(changes);
  return (
    <AlertDialog open onOpenChange={(open) => !open && onCancel()}>
      <AlertDialogContent className="max-w-md">
        <AlertDialogHeader>
          <AlertDialogTitle>
            Send {keys.length} {keys.length === 1 ? "change" : "changes"} to the inverter?
          </AlertDialogTitle>
          <AlertDialogDescription>
            {intro} Only what is listed here is sent. Each value is read back to check it.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <ul className="max-h-[50vh] overflow-y-auto divide-y divide-border">
          {keys.map((key) => {
            const field = findField(profile, key)?.field;
            return (
              <li key={key} className="py-2.5 text-sm">
                <p className="font-medium">{field?.label ?? key}</p>
                <p className="text-muted-foreground tabular-nums">
                  {formatValue(field, saved[key])} <span aria-label="changes to">→</span>{" "}
                  <span className="font-semibold text-foreground">
                    {formatValue(field, changes[key])}
                  </span>
                </p>
              </li>
            );
          })}
        </ul>
        <AlertDialogFooter>
          <AlertDialogCancel>Go back</AlertDialogCancel>
          <AlertDialogAction onClick={onConfirm}>Send to inverter</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
