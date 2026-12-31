import { useEffect, useState } from "react";
import { Battery, Bell, WifiOff, Zap, ZapOff } from "lucide-react";
import { Slider } from "@/components/ui/slider";
import { Switch } from "@/components/ui/switch";
import { useUserRole } from "@/contexts/UserRoleContext";
import { useAlertRules } from "@/hooks/useAlerts";
import { organizationsService } from "@/api/services/organizations.service";
import type { AlertRule, Organization } from "@/api/types";
import { toast } from "sonner";

/** The four measurements the server checks, in the order they are shown. */
const ICONS = {
  device_offline: WifiOff,
  inverter_fault: Zap,
  battery_soc: Battery,
  grid_outage: ZapOff,
};
const ORDER = Object.keys(ICONS);
type Metric = keyof typeof ICONS;

/** Which alerts the app shows. The server creates the rules with its first check of a site. */
export function NotificationSettingsPanel() {
  const [organizations, setOrganizations] = useState<Organization[] | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    organizationsService
      .listOrganizations()
      .then(({ items }) => setOrganizations(items))
      .catch(() => setFailed(true));
  }, []);

  if (failed) return <p className="text-sm text-destructive">The alert settings could not be loaded.</p>;
  if (!organizations) return <p className="text-sm text-muted-foreground">Loading alert settings...</p>;
  return (
    <div className="space-y-6">
      {organizations.map((organization) => (
        <OrganizationAlerts
          key={organization.id}
          organization={organization}
          showName={organizations.length > 1}
        />
      ))}
    </div>
  );
}

function OrganizationAlerts({ organization, showName }: { organization: Organization; showName: boolean }) {
  const { rules, isLoading, error, toggleRule, updateRule } = useAlertRules(organization.id);
  const canChange = useUserRole().hasPermission("edit_settings");   // viewers only look
  const [saving, setSaving] = useState<string | null>(null);

  const shown = rules
    .filter((rule) => rule.condition.metric in ICONS)
    .sort((a, b) => ORDER.indexOf(a.condition.metric) - ORDER.indexOf(b.condition.metric));

  const save = async (rule: AlertRule, change: () => Promise<unknown>, done: string) => {
    setSaving(rule.id);
    try {
      await change();
      toast.success(done);
    } catch {
      toast.error(`"${rule.name}" could not be changed`);
    } finally {
      setSaving(null);
    }
  };

  return (
    <section className="glass-card p-6">
      <div className="flex items-center gap-3 mb-6">
        <div className="w-10 h-10 rounded-lg bg-primary/20 flex items-center justify-center">
          <Bell className="w-5 h-5 text-primary" />
        </div>
        <div>
          <h3 className="text-lg font-semibold text-foreground">
            Alerts in the app{showName && ` – ${organization.name}`}
          </h3>
          <p className="text-sm text-muted-foreground">
            Checked every two minutes. An alert closes by itself when the problem is over.
          </p>
        </div>
      </div>

      {error ? (
        <p className="text-sm text-destructive">The alert settings could not be loaded.</p>
      ) : isLoading && !rules.length ? (
        <p className="text-sm text-muted-foreground">Loading alert settings...</p>
      ) : !shown.length ? (
        <p className="text-sm text-muted-foreground">
          The alerts appear here a few minutes after the first site is added.
        </p>
      ) : (
        <div className="space-y-3">
          {shown.map((rule) => {
            const Icon = ICONS[rule.condition.metric as Metric];
            return (
              <div key={rule.id} className="p-4 rounded-lg bg-secondary/30 space-y-3">
                <div className="flex items-center justify-between gap-4">
                  <div className="flex items-center gap-3">
                    <Icon className="w-5 h-5 shrink-0 text-muted-foreground" />
                    <div>
                      <p className="font-medium text-foreground">{rule.name}</p>
                      <p className="text-sm text-muted-foreground">{rule.description}</p>
                    </div>
                  </div>
                  <Switch
                    aria-label={rule.name}
                    checked={rule.is_active}
                    disabled={!canChange || saving === rule.id}
                    onCheckedChange={(on) =>
                      save(rule, () => toggleRule(rule.id, on), `${rule.name}: ${on ? "on" : "off"}`)
                    }
                  />
                </div>
                {rule.condition.metric === "battery_soc" && rule.is_active && (
                  <BatteryLimit
                    key={rule.condition.threshold}
                    value={rule.condition.threshold}
                    disabled={!canChange || saving === rule.id}
                    onSave={(threshold) =>
                      save(
                        rule,
                        () => updateRule(rule.id, { condition: { ...rule.condition, threshold } }),
                        `Battery limit: ${threshold} %`
                      )
                    }
                  />
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}

function BatteryLimit(props: { value: number; disabled: boolean; onSave: (value: number) => void }) {
  const [value, setValue] = useState(props.value);
  return (
    <div className="pl-8 space-y-2">
      <div className="flex items-center justify-between text-sm">
        <span className="text-muted-foreground">Alert below</span>
        <span className="font-mono font-medium text-foreground">{value} %</span>
      </div>
      <Slider
        aria-label="Battery limit"
        value={[value]}
        min={5}
        max={50}
        step={1}
        disabled={props.disabled}
        onValueChange={([next]) => setValue(next)}
        onValueCommit={([next]) => next !== props.value && props.onSave(next)}
      />
    </div>
  );
}
