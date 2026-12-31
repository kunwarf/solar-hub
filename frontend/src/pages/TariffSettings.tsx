import { useState, useEffect, useCallback } from 'react';
import { useSearchParams } from 'react-router-dom';
import { motion } from 'framer-motion';
import { AppLayout } from '@/components/layout/AppLayout';
import { AppHeader } from '@/components/layout/AppHeader';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Label } from '@/components/ui/label';
import { Input } from '@/components/ui/input';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Separator } from '@/components/ui/separator';
import { Badge } from '@/components/ui/badge';
import { Accordion, AccordionContent, AccordionItem, AccordionTrigger } from '@/components/ui/accordion';
import { useToast } from '@/hooks/use-toast';
import { useTariff } from '@/contexts/TariffContext';
import { BillBreakdownChart } from '@/components/tariff/BillBreakdownChart';
import { sitesService } from '@/api/services/sites.service';
import type { Site } from '@/api/types';
import {
  DISCO_LIST,
  CONSUMER_CATEGORY_LABELS,
  RESIDENTIAL_SUBCATEGORY_LABELS,
  CONNECTION_TYPE_LABELS,
  RESIDENTIAL_PROTECTED_SLABS,
  RESIDENTIAL_UNPROTECTED_SLABS,
  ELECTRICITY_DUTY_RATE,
  GST_RATE,
  GST_THRESHOLD,
  TV_FEE,
  NET_METERING_EXPORT_RATE,
  ConsumerCategory,
  ResidentialSubcategory,
  ConnectionType,
  DiscoCode,
} from '@/data/pakistanTariffs';
import {
  Zap,
  Building2,
  Factory,
  Tractor,
  Home,
  Info,
  Calculator,
  Save,
  RotateCcw,
  MapPin,
  Receipt,
  SunMedium,
  Loader2,
} from 'lucide-react';

const MAX_LOAD_KW = 500;
const positive = (text: string) => Number(text) > 0;

const TariffSettings = () => {
  const { toast } = useToast();
  const [searchParams] = useSearchParams();
  const {
    config,
    updateConfig,
    resetConfig,
    calculateMonthlyBill,
  } = useTariff();

  const [isSaving, setIsSaving] = useState(false);
  const [site, setSite] = useState<Site | null>(null);
  // As typed. Empty until known: goals use it as the export limit, so it is never guessed.
  const [load, setLoad] = useState('');
  // Empty: 25, which most companies use.
  const [minimum, setMinimum] = useState('');
  const minimumValid = minimum === '' || (Number(minimum) >= 0 && Number(minimum) <= 100);
  // Asked only while the site has no system details, which the server needs to store the rest.
  const [system, setSystem] = useState({ panels: '', panelWatts: '', inverterKw: '', batteryKwh: '' });
  const needsSystem = !!site && !site.configuration;
  const systemValid = Number.isInteger(Number(system.panels)) &&
    [system.panels, system.panelWatts, system.inverterKw].every(positive) && Number(system.batteryKwh) >= 0;
  const loadValid = load === ''
    ? !site?.configuration?.sanctioned_load_kw
    : positive(load) && Number(load) <= MAX_LOAD_KW;

  // Test calculation state
  const [testUnits, setTestUnits] = useState(350);
  const [testExport, setTestExport] = useState(100);
  const testBill = calculateMonthlyBill(testUnits, testExport);

  // Load site on mount to get existing disco_provider + tariff_category
  const loadSite = useCallback(async () => {
    const urlSiteId = searchParams.get('site_id');
    try {
      let loadedSite: Site | null = null;
      if (urlSiteId) {
        loadedSite = await sitesService.getSite(urlSiteId);
      } else {
        const result = await sitesService.listSites();
        if (result?.items?.length > 0) {
          loadedSite = result.items[0];
        }
      }
      if (loadedSite) {
        setSite(loadedSite);
        // Pre-populate local tariff config from site configuration
        const cfg = loadedSite.configuration;
        if (cfg) {
          updateConfig({ netMeteringEnabled: cfg.net_metering_enabled });
        }
        if (cfg?.sanctioned_load_kw) {
          setLoad(String(cfg.sanctioned_load_kw));
          updateConfig({ sanctionedLoad: cfg.sanctioned_load_kw });
        }
        setMinimum(cfg?.minimum_demand_pct == null ? '' : String(cfg.minimum_demand_pct));
        if (cfg?.disco_provider) {
          updateConfig({ disco: cfg.disco_provider.toUpperCase() as DiscoCode });
        }
        if (cfg?.tariff_category) {
          updateConfig({ consumerCategory: cfg.tariff_category as ConsumerCategory });
        }
      }
    } catch {
      // Site not critical for local calculator — continue silently
    }
  }, [searchParams, updateConfig]);

  useEffect(() => { loadSite(); }, [loadSite]);

  const handleSave = async () => {
    setIsSaving(true);
    try {
      // Save disco_provider + tariff_category to backend if we have a site
      if (site) {
        const existingCfg = site.configuration;
        const result = await sitesService.updateSite(site.id, {
          configuration: {
            ...(existingCfg ? {
              system_capacity_kw: existingCfg.system_capacity_kw,
              panel_count: existingCfg.panel_count,
              panel_wattage: existingCfg.panel_wattage,
              inverter_capacity_kw: existingCfg.inverter_capacity_kw,
            } : {
              system_capacity_kw: Number(system.panels) * Number(system.panelWatts) / 1000,
              panel_count: Number(system.panels),
              panel_wattage: Number(system.panelWatts),
              inverter_capacity_kw: Number(system.inverterKw),
              battery_capacity_kwh: Number(system.batteryKwh) || null,
            }),
            ...(load !== '' && { sanctioned_load_kw: Number(load) }),
            ...((minimum !== '' || existingCfg?.minimum_demand_pct != null) && {
              minimum_demand_pct: minimum === '' ? null : Number(minimum),
            }),
            net_metering_enabled: config.netMeteringEnabled,
            disco_provider: config.disco,
            tariff_category: config.consumerCategory,
          } as any,
        });
        if (!result.success) throw new Error(result.error);
        if (result.site) setSite(result.site);
      }
      toast({
        title: 'Tariff Settings Saved',
        description: 'Your electricity tariff configuration has been updated.',
      });
    } catch {
      toast({
        title: 'Save Failed',
        description: 'Failed to save tariff settings. Please try again.',
        variant: 'destructive',
      });
    } finally {
      setIsSaving(false);
    }
  };

  const handleReset = () => {
    resetConfig();
    toast({
      title: 'Settings Reset',
      description: 'Tariff settings have been reset to defaults.',
    });
  };

  const getCategoryIcon = (category: ConsumerCategory) => {
    switch (category) {
      case 'residential': return <Home className="h-4 w-4" />;
      case 'commercial': return <Building2 className="h-4 w-4" />;
      case 'industrial': return <Factory className="h-4 w-4" />;
      case 'agricultural': return <Tractor className="h-4 w-4" />;
    }
  };

  const formatCurrency = (amount: number) => {
    return `Rs. ${amount.toLocaleString('en-PK', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  };

  const selectedDisco = DISCO_LIST.find(d => d.code === config.disco);
  const currentSlabs = config.residentialSubcategory === 'protected' 
    ? RESIDENTIAL_PROTECTED_SLABS 
    : RESIDENTIAL_UNPROTECTED_SLABS;

  return (
    <AppLayout>
      <AppHeader 
        title="Tariff Settings" 
        subtitle="Configure Pakistani DISCO electricity tariff"
      />
      
      <div className="p-6 space-y-6 max-w-4xl mx-auto">
        {/* DISCO Selection */}
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
        >
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <Zap className="h-5 w-5 text-primary" />
                Distribution Company (DISCO)
              </CardTitle>
              <CardDescription>
                Select your electricity distribution company
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="space-y-2">
                <Label>Select DISCO</Label>
                <Select
                  value={config.disco}
                  onValueChange={(value: DiscoCode) => updateConfig({ disco: value })}
                >
                  <SelectTrigger className="w-full">
                    <SelectValue placeholder="Select your DISCO" />
                  </SelectTrigger>
                  <SelectContent>
                    {DISCO_LIST.map((disco) => (
                      <SelectItem key={disco.code} value={disco.code}>
                        <div className="flex items-center gap-2">
                          <span className="font-medium">{disco.name}</span>
                          <span className="text-muted-foreground text-xs">- {disco.region}</span>
                        </div>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              
              {selectedDisco && (
                <div className="flex items-start gap-3 p-3 rounded-lg bg-muted/50">
                  <MapPin className="h-5 w-5 text-primary mt-0.5" />
                  <div>
                    <p className="font-medium">{selectedDisco.fullName}</p>
                    <p className="text-sm text-muted-foreground">{selectedDisco.region}</p>
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        </motion.div>

        {/* Consumer Category */}
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ delay: 0.1 }}
        >
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <Building2 className="h-5 w-5 text-primary" />
                Consumer Category
              </CardTitle>
              <CardDescription>
                Select your connection type and category
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-6">
              {/* Category Selection */}
              <div className="space-y-3">
                <Label>Category</Label>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                  {(Object.entries(CONSUMER_CATEGORY_LABELS) as [ConsumerCategory, string][]).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => updateConfig({ 
                        consumerCategory: key,
                        residentialSubcategory: key === 'residential' ? config.residentialSubcategory : undefined,
                      })}
                      className={`flex flex-col items-center gap-2 p-4 rounded-lg border-2 transition-all ${
                        config.consumerCategory === key
                          ? 'border-primary bg-primary/5'
                          : 'border-muted hover:border-muted-foreground/30'
                      }`}
                    >
                      {getCategoryIcon(key)}
                      <span className="text-sm font-medium">{label}</span>
                    </button>
                  ))}
                </div>
              </div>

              {/* Residential Subcategory */}
              {config.consumerCategory === 'residential' && (
                <div className="space-y-3">
                  <Label>Subcategory</Label>
                  <div className="grid grid-cols-2 gap-3">
                    {(Object.entries(RESIDENTIAL_SUBCATEGORY_LABELS) as [ResidentialSubcategory, string][]).map(([key, label]) => (
                      <button
                        key={key}
                        type="button"
                        onClick={() => updateConfig({ residentialSubcategory: key })}
                        className={`p-4 rounded-lg border-2 transition-all text-left ${
                          config.residentialSubcategory === key
                            ? 'border-primary bg-primary/5'
                            : 'border-muted hover:border-muted-foreground/30'
                        }`}
                      >
                        <p className="font-medium">{label}</p>
                        <p className="text-xs text-muted-foreground mt-1">
                          {key === 'protected' 
                            ? 'Lower rates for consumers using ≤200 units' 
                            : 'Standard rates for all usage levels'}
                        </p>
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {/* Connection Type */}
              <div className="grid grid-cols-2 gap-4">
                <div className="space-y-2">
                  <Label>Connection Type</Label>
                  <Select
                    value={config.connectionType}
                    onValueChange={(value: ConnectionType) => updateConfig({ connectionType: value })}
                  >
                    <SelectTrigger>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {(Object.entries(CONNECTION_TYPE_LABELS) as [ConnectionType, string][]).map(([key, label]) => (
                        <SelectItem key={key} value={key}>{label}</SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>

                <div className="space-y-2">
                  <Label htmlFor="sanctioned-load">Sanctioned Load (kW)</Label>
                  <Input
                    id="sanctioned-load"
                    type="number"
                    inputMode="decimal"
                    step="any"
                    max={MAX_LOAD_KW}
                    value={load}
                    aria-invalid={!loadValid}
                    aria-describedby="sanctioned-load-help"
                    onChange={(e) => {
                      setLoad(e.target.value);
                      if (positive(e.target.value)) updateConfig({ sanctionedLoad: Number(e.target.value) });
                    }}
                  />
                  <p id="sanctioned-load-help" className={`text-xs ${loadValid ? 'text-muted-foreground' : 'text-destructive'}`}>
                    {loadValid
                      ? 'Printed on your bill. Goals never send more than this to the grid.'
                      : `Enter a number above 0, up to ${MAX_LOAD_KW}.`}
                  </p>
                </div>

                <div className="space-y-2">
                  <Label htmlFor="minimum-demand">Minimum billed demand (%)</Label>
                  <Input
                    id="minimum-demand"
                    type="number"
                    inputMode="decimal"
                    step="any"
                    min={0}
                    max={100}
                    placeholder="25"
                    value={minimum}
                    aria-invalid={!minimumValid}
                    aria-describedby="minimum-demand-help"
                    onChange={(e) => setMinimum(e.target.value)}
                  />
                  <p id="minimum-demand-help" className={`text-xs ${minimumValid ? 'text-muted-foreground' : 'text-destructive'}`}>
                    {minimumValid
                      ? 'Share of the sanctioned load your company bills as demand anyway. Empty means 25%.'
                      : 'Enter a number from 0 to 100.'}
                  </p>
                </div>
              </div>
            </CardContent>
          </Card>
        </motion.div>

        {needsSystem && (
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <SunMedium className="h-5 w-5 text-primary" />
                Your solar system
              </CardTitle>
              <CardDescription>Needed once, before these settings can be saved for your home</CardDescription>
            </CardHeader>
            <CardContent className="grid gap-4 sm:grid-cols-2">
              {([
                ['panels', 'Number of panels'],
                ['panelWatts', 'Watts per panel'],
                ['inverterKw', 'Inverter size (kW)'],
                ['batteryKwh', 'Battery size (kWh), empty if none'],
              ] as const).map(([key, label]) => (
                <div key={key} className="space-y-2">
                  <Label htmlFor={`system-${key}`}>{label}</Label>
                  <Input
                    id={`system-${key}`}
                    type="number"
                    inputMode="decimal"
                    step="any"
                    min={0}
                    value={system[key]}
                    onChange={(e) => setSystem((s) => ({ ...s, [key]: e.target.value }))}
                  />
                </div>
              ))}
              {!systemValid && (
                <p className="text-xs text-muted-foreground sm:col-span-2">
                  Fill in the panels and the inverter to save.
                </p>
              )}
            </CardContent>
          </Card>
        )}

        {/* Net Metering */}
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ delay: 0.2 }}
        >
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <SunMedium className="h-5 w-5 text-primary" />
                Net Metering
              </CardTitle>
              <CardDescription>
                Configure solar export and net metering settings
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="flex items-center justify-between">
                <div className="space-y-0.5">
                  <Label>Net Metering Enabled</Label>
                  <p className="text-sm text-muted-foreground">
                    Export excess solar to grid and receive credits
                  </p>
                </div>
                <Switch
                  checked={config.netMeteringEnabled}
                  onCheckedChange={(checked) => updateConfig({ netMeteringEnabled: checked })}
                />
              </div>
              
              {config.netMeteringEnabled && (
                <div className="flex items-center gap-3 p-3 rounded-lg bg-green-500/10 border border-green-500/20">
                  <Info className="h-5 w-5 text-green-500" />
                  <div>
                    <p className="text-sm font-medium text-green-600 dark:text-green-400">
                      NEPRA Approved Export Rate
                    </p>
                    <p className="text-lg font-bold text-green-600 dark:text-green-400">
                      Rs. {NET_METERING_EXPORT_RATE}/kWh
                    </p>
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        </motion.div>

        {/* Tariff Slabs Reference */}
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ delay: 0.4 }}
        >
          <Accordion type="single" collapsible>
            <AccordionItem value="slabs">
              <AccordionTrigger className="text-left">
                <div className="flex items-center gap-2">
                  <Receipt className="h-5 w-5 text-primary" />
                  <span>Current Tariff Slabs</span>
                  <Badge variant="secondary" className="ml-2">
                    {config.consumerCategory === 'residential' 
                      ? config.residentialSubcategory === 'protected' ? 'Protected' : 'Unprotected'
                      : CONSUMER_CATEGORY_LABELS[config.consumerCategory]}
                  </Badge>
                </div>
              </AccordionTrigger>
              <AccordionContent>
                <div className="space-y-4 pt-4">
                  {config.consumerCategory === 'residential' && (
                    <div className="overflow-x-auto">
                      <table className="w-full text-sm">
                        <thead>
                          <tr className="border-b">
                            <th className="text-left py-2 px-3">Units Range</th>
                            <th className="text-right py-2 px-3">Rate (Rs/kWh)</th>
                          </tr>
                        </thead>
                        <tbody>
                          {currentSlabs.map((slab, index) => (
                            <tr key={index} className="border-b border-muted">
                              <td className="py-2 px-3">
                                {slab.minUnits} - {slab.maxUnits ?? '∞'} units
                              </td>
                              <td className="text-right py-2 px-3 font-mono font-medium">
                                Rs. {slab.ratePerKwh.toFixed(2)}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                  
                  <Separator />
                  
                  <div className="grid grid-cols-2 gap-4 text-sm">
                    <div className="space-y-2">
                      <p className="font-medium">Additional Charges:</p>
                      <ul className="space-y-1 text-muted-foreground">
                        <li>• Electricity Duty: {(ELECTRICITY_DUTY_RATE * 100).toFixed(1)}%</li>
                        <li>• GST: {(GST_RATE * 100)}% (on bills &gt; Rs. {GST_THRESHOLD.toLocaleString()})</li>
                        <li>• TV Fee: Rs. {TV_FEE}</li>
                      </ul>
                    </div>
                    <div className="space-y-2">
                      <p className="font-medium">Fixed Charges (Monthly):</p>
                      <ul className="space-y-1 text-muted-foreground">
                        <li>• Single Phase: Rs. 75</li>
                        <li>• Three Phase: Rs. 150</li>
                      </ul>
                    </div>
                  </div>
                </div>
              </AccordionContent>
            </AccordionItem>
          </Accordion>
        </motion.div>

        {/* Bill Calculator */}
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ delay: 0.5 }}
        >
          <Card className="border-primary/20">
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <Calculator className="h-5 w-5 text-primary" />
                Bill Calculator
              </CardTitle>
              <CardDescription>
                Test your tariff configuration with sample values
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-6">
              <div className="grid grid-cols-2 gap-4">
                <div className="space-y-2">
                  <Label>Units Consumed</Label>
                  <Input
                    type="number"
                    min={0}
                    value={testUnits}
                    onChange={(e) => setTestUnits(parseInt(e.target.value) || 0)}
                  />
              </div>
              
              {config.netMeteringEnabled && (
                <div className="space-y-2">
                  <Label>Units Exported</Label>
                  <Input
                    type="number"
                    min={0}
                    value={testExport}
                    onChange={(e) => setTestExport(parseInt(e.target.value) || 0)}
                  />
                </div>
              )}
            </div>

            <Separator />

            {/* Visual Bill Breakdown Chart */}
            <BillBreakdownChart bill={testBill} />

            <Separator />

            {/* Detailed Bill Breakdown */}
            <div className="space-y-3">
              <p className="text-sm font-medium text-muted-foreground">Detailed Breakdown</p>
              <div className="flex justify-between text-sm">
                <span>Energy Charges</span>
                <span className="font-mono">{formatCurrency(testBill.energyCharges)}</span>
              </div>
              <div className="flex justify-between text-sm">
                <span>Fixed Charges</span>
                <span className="font-mono">{formatCurrency(testBill.fixedCharges)}</span>
              </div>
              <div className="flex justify-between text-sm">
                <span>Fuel Price Adjustment</span>
                <span className="font-mono">{formatCurrency(testBill.fuelPriceAdjustment)}</span>
              </div>
              <div className="flex justify-between text-sm">
                <span>Quarterly Adjustment</span>
                <span className="font-mono">{formatCurrency(testBill.quarterlyTariffAdjustment)}</span>
              </div>
              <Separator />
              <div className="flex justify-between text-sm">
                <span>Electricity Duty (1.5%)</span>
                <span className="font-mono">{formatCurrency(testBill.electricityDuty)}</span>
              </div>
              {testBill.gst > 0 && (
                <div className="flex justify-between text-sm">
                  <span>GST (17%)</span>
                  <span className="font-mono">{formatCurrency(testBill.gst)}</span>
                </div>
              )}
              <div className="flex justify-between text-sm">
                <span>TV Fee</span>
                <span className="font-mono">{formatCurrency(testBill.tvFee)}</span>
              </div>
              {config.netMeteringEnabled && testBill.exportCredits > 0 && (
                <div className="flex justify-between text-sm text-green-600 dark:text-green-400">
                  <span>Export Credits ({testExport} units)</span>
                  <span className="font-mono">-{formatCurrency(testBill.exportCredits)}</span>
                </div>
              )}
              <Separator />
              <div className="flex justify-between text-lg font-bold">
                <span>Total Amount</span>
                <span className="font-mono text-primary">{formatCurrency(testBill.totalAmount)}</span>
              </div>
            </div>
          </CardContent>
        </Card>
      </motion.div>

        {/* Action Buttons */}
        <div className="flex gap-3 justify-end">
          <Button variant="outline" onClick={handleReset} disabled={isSaving}>
            <RotateCcw className="h-4 w-4 mr-2" />
            Reset to Defaults
          </Button>
          <Button onClick={handleSave} disabled={isSaving || !loadValid || !minimumValid || (needsSystem && !systemValid)}>
            {isSaving ? (
              <Loader2 className="h-4 w-4 mr-2 animate-spin" />
            ) : (
              <Save className="h-4 w-4 mr-2" />
            )}
            Save Settings
          </Button>
        </div>
      </div>
    </AppLayout>
  );
};

export default TariffSettings;
