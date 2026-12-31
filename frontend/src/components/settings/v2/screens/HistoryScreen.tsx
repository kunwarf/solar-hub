/** Who or which goal changed which setting, newest first. */
import type { SettingSave } from "@/api/services/device-commands.service";
import type { DeviceProfile } from "../profiles/types";
import { Button, ScreenHeader } from "../primitives";
import { authorName, findField, formatValue } from "../settingValue";

const OUTCOME: Record<string, string> = {
  rejected: "Not accepted",
  not_confirmed: "Sent, but not confirmed",
  not_written: "Not sent",
  rolled_back: "Put back to the old value",
};

export function HistoryScreen({
  profile,
  saves,
  loading,
  failed,
  hasMore,
  onMore,
  onRetry,
  onBack,
}: {
  profile: DeviceProfile;
  saves: SettingSave[];
  loading: boolean;
  failed: boolean;
  hasMore: boolean;
  onMore: () => void;
  onRetry: () => void;
  onBack: () => void;
}) {
  return (
    <div className="min-h-screen pb-16">
      <ScreenHeader onBack={onBack} title="Change history" subtitle="Changes sent from this app" />
      <main className="max-w-3xl mx-auto px-4 sm:px-6 py-6 flex flex-col gap-4">
        {saves.map((save) => (
          <section
            key={save.id}
            aria-label={`Changes by ${authorName(save.author)}`}
            className="rounded-2xl bg-white dark:bg-zinc-900 border border-zinc-200 dark:border-zinc-800 px-5 py-4"
          >
            <div className="flex flex-wrap items-baseline justify-between gap-x-3">
              <h2 className="text-[14.5px] font-semibold">{authorName(save.author)}</h2>
              <time dateTime={save.at} className="text-[13px] text-zinc-500 dark:text-zinc-400">
                {new Date(save.at).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })}
              </time>
            </div>
            {save.author.reason && (
              <p className="mt-1 text-[13px] text-zinc-600 dark:text-zinc-300">{save.author.reason}</p>
            )}
            <ul className="mt-2 divide-y divide-zinc-100 dark:divide-zinc-800">
              {save.changes.map((change) => {
                const found = findField(profile, change.key);
                const saved = change.status === "saved";
                return (
                  <li key={change.key} className="py-2.5 text-[13.5px]">
                    <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5">
                      <span className="text-zinc-700 dark:text-zinc-300">
                        {found?.field.label ?? change.key}
                        {found && (
                          <span className="ml-2 text-[12px] text-zinc-500 dark:text-zinc-400">
                            {found.section}
                          </span>
                        )}
                      </span>
                      <span className="tabular-nums text-zinc-500 dark:text-zinc-400">
                        {change.previous != null && (
                          <>
                            {formatValue(found?.field, change.previous)}{" "}
                            <span aria-label="changed to">→</span>{" "}
                          </>
                        )}
                        <span className={saved ? "font-semibold text-zinc-900 dark:text-zinc-100" : "line-through"}>
                          {formatValue(found?.field, saved ? change.value : change.requested)}
                        </span>
                      </span>
                    </div>
                    {!saved && (
                      <p className="mt-0.5 text-[13px] text-amber-700 dark:text-amber-400">
                        {OUTCOME[change.status] ?? change.status}
                        {change.status === "rejected" && change.error ? `: ${change.error}` : ""}
                      </p>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        ))}
        {failed ? (
          <div role="alert" className="flex flex-wrap items-center justify-between gap-3 text-[13px] text-zinc-600 dark:text-zinc-300">
            Could not load the history.
            <Button variant="outline" onClick={onRetry}>Try again</Button>
          </div>
        ) : loading && saves.length === 0 ? (
          <p role="status" className="text-center py-10 text-[13px] text-zinc-500 dark:text-zinc-400">Loading…</p>
        ) : saves.length === 0 ? (
          <p className="text-center py-10 text-[13px] text-zinc-500 dark:text-zinc-400">
            No setting has been changed from this app yet.
          </p>
        ) : (
          hasMore && (
            <Button variant="outline" className="self-center" onClick={onMore} pending={loading}>
              Show older changes
            </Button>
          )
        )}
      </main>
    </div>
  );
}
