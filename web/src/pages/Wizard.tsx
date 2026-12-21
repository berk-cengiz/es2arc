// Yeni proje / kaynak sihirbazı: ES'e bağlan, indeks ailelerini keşfet, seç, öneriyle ayarla,
// deneme günü aktar, sonucu gör, gece arşivlemeyi aç.
import { useEffect, useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Accordion, Alert, Anchor, Badge, Button, Card, Checkbox, Code, Group, List, Loader, NumberInput, PasswordInput,
  SegmentedControl, Select, SimpleGrid, Stack, Stepper, Switch, Table, Text, Textarea, TextInput, Title, Tooltip,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { IconAlertTriangle, IconArrowLeft, IconBan, IconCheck, IconPlugConnected } from "@tabler/icons-react";
import {
  api, type DiscoveryFamily, type DiscoveryJob, type Meta, type Task, type TenantConfig, type TenantSummary,
} from "../api";
import { ErrorAlert, StatusBadge, useTenants } from "../components";
import { bytes, dateShort, num } from "../format";
import { t } from "../i18n";

const ID_RE = /^[a-z0-9][a-z0-9-]{1,62}$/;

/** ES joker deseni (yalnız *, virgülle çoklu) bir indeks adına uyuyor mu. */
function globMatch(pattern: string, name: string): boolean {
  return pattern.split(",").some((p) => {
    const re = p.trim().replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*");
    return new RegExp(`^${re}$`).test(name);
  });
}
const ALIGN_BOTTOM = { alignItems: "end" } as const;

type Choice = DiscoveryFamily & { on: boolean; srcName: string; pat: string; ts: string; prof: string; slices: number; batch: number; day: string };

const GRAN: Record<string, string> = {
  daily: "günlük", monthly: "aylık", "monthly-split": "ay içinde parçalı", yearly: "yıllık", rollover: "rollover",
  none: "tarihsiz", mixed: "karışık", datastream: "veri akışı",
};

export function WizardPage() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const tenants = useTenants();
  const meta = useQuery({ queryKey: ["meta"], queryFn: () => api.get<Meta>("/api/meta") });

  const [step, setStep] = useState(0);
  // 1) bağlantı
  const [mode, setMode] = useState<"new" | "existing">(params.get("tenant") ? "existing" : "new");
  const [tenantId, setTenantId] = useState(params.get("tenant") ?? "");
  const [tenantName, setTenantName] = useState("");
  const [url, setUrl] = useState("");
  const [authType, setAuthType] = useState<"basic" | "api_key" | "none">("basic");
  const [username, setUsername] = useState("elastic");
  const [secret, setSecret] = useState("");
  const [verify, setVerify] = useState(true);
  const [job, setJob] = useState<string | null>(null);
  // 2) aileler
  const [choices, setChoices] = useState<Choice[]>([]);
  // 3) ayarlar
  const [years, setYears] = useState(5);
  const [lock, setLock] = useState<"none" | "governance" | "compliance">("governance");
  const [esDeletes, setEsDeletes] = useState(false);
  const [esDays, setEsDays] = useState(90);
  const [notes, setNotes] = useState("");
  const [runTests, setRunTests] = useState(true);
  // 5) deneme
  const [created, setCreated] = useState<{ tenant: string; tasks: { source: string; day: string; task_id: number }[] } | null>(null);

  const existingTenant = useQuery({
    queryKey: ["tenant", tenantId],
    enabled: mode === "existing" && !!tenantId,
    queryFn: () => api.get<TenantConfig>(`/api/tenants/${tenantId}`),
  });
  const existingNames = useMemo(() => new Set((existingTenant.data?.sources ?? []).map((s) => s.name)), [existingTenant.data]);
  // Mevcut projede bu ES için kayıtlı şifre varsa şifre alanı boş bırakılabilir
  const savedAuth = useMemo(() => {
    const u = url.trim().replace(/\/+$/, "");
    return (existingTenant.data?.sources ?? []).find((s) => s.url.replace(/\/+$/, "") === u && s.auth.type === authType)?.auth;
  }, [existingTenant.data, url, authType]);
  useEffect(() => {
    // Mevcut projede ES adresi ve kullanıcı ilk kaynaktan önerilir
    const first = existingTenant.data?.sources[0];
    if (first && !url) {
      setUrl(first.url);
      setAuthType(first.auth.type === "none" ? "none" : first.auth.type);
      if (first.auth.username) setUsername(first.auth.username);
      setVerify(first.verify_certs);
    }
  }, [existingTenant.data]); // eslint-disable-line react-hooks/exhaustive-deps

  const conn = () => ({
    url: url.trim(), verify_certs: verify, auth_type: authType, username: authType === "basic" ? username : null,
    secret: secret || null, tenant: mode === "existing" ? tenantId : null,
  });

  const start = useMutation({
    mutationFn: () => api.post<{ id: string }>("/api/discover", conn()),
    onSuccess: (r) => setJob(r.id),
  });
  const discovery = useQuery({
    queryKey: ["discover", job],
    enabled: !!job,
    queryFn: () => api.get<DiscoveryJob>(`/api/discover/${job}`),
    refetchInterval: (q) => (q.state.data?.status === "running" || !q.state.data ? 2000 : false),
  });
  const result = discovery.data?.status === "done" ? discovery.data.result : undefined;
  // Desen metni farklı olsa da (ör. x-* ile x-20*) aynı indeksleri kapsayan aile zaten kaynaktır
  const takenBy = useMemo(() => {
    const u = url.trim().replace(/\/+$/, "");
    const same = (existingTenant.data?.sources ?? []).filter((s) => s.url.replace(/\/+$/, "") === u);
    const out = new Map<string, string>();
    for (const f of result?.families ?? []) {
      const owner = same.find((s) => f.indices.some((i) => globMatch(s.indices, i)));
      if (owner) out.set(f.pattern, owner.name);
    }
    return out;
  }, [existingTenant.data, url, result]);

  useEffect(() => {
    if (!result) return;
    setChoices(result.families.map((f) => {
      const taken = takenBy.has(f.pattern);
      let name = f.name;
      for (let n = 2; existingNames.has(name); n++) name = `${f.name}-${n}`;
      return {
        ...f, on: f.selected && !taken, srcName: name, pat: f.pattern, ts: f.timestamp_field ?? "",
        prof: f.profile, slices: f.settings.parallel_slices, batch: f.settings.batch_size, day: f.test_day ?? "",
      };
    }));
    // ILM bu verileri siliyorsa saklama önerisi ondan gelir
    const del = result.families.filter((f) => f.selected && f.es_delete_days).map((f) => f.es_delete_days!);
    setEsDeletes(del.length > 0);
    if (del.length) setEsDays(Math.min(...del));
    setStep(1);
  }, [result]); // eslint-disable-line react-hooks/exhaustive-deps

  const picked = choices.filter((c) => c.on);
  const up = (i: number, patch: Partial<Choice>) => setChoices((cs) => cs.map((c, j) => (j === i ? { ...c, ...patch } : c)));

  const apply = useMutation({
    mutationFn: () => api.post<{ tenant: string; tasks: { source: string; day: string; task_id: number }[] }>("/api/wizard/apply", {
      connection: conn(), tenant_id: tenantId, new_tenant: mode === "new", tenant_name: tenantName || tenantId, notes,
      archive_years: years, lock, es_deletes: esDeletes, es_days: esDays, run_tests: runTests,
      sources: picked.map((c) => ({
        name: c.srcName, indices: c.pat, timestamp_field: c.ts, profile: c.prof, fields: c.fields,
        parallel_slices: c.slices, batch_size: c.batch, max_file_mb: c.settings.max_file_mb, test_day: c.day || null,
      })),
    }),
    onSuccess: (r) => {
      setCreated(r);
      setStep(4);
      qc.invalidateQueries({ queryKey: ["tenants"] });
      qc.invalidateQueries({ queryKey: ["tenant", r.tenant] });
    },
  });

  // --- adım kontrolleri
  const connErrors: string[] = [];
  if (mode === "new" && !ID_RE.test(tenantId)) connErrors.push(t("Proje kimliği: küçük harf, rakam, tire (2-63)"));
  if (mode === "new" && (tenants.data ?? []).some((x) => x.id === tenantId)) connErrors.push(t("Bu kimlikle bir proje zaten var"));
  if (mode === "existing" && !tenantId) connErrors.push(t("Proje seçin"));
  if (!/^https?:\/\/\S+/.test(url.trim())) connErrors.push(t("ES adresi http:// ya da https:// ile başlamalı"));
  if (authType !== "none" && !secret && !savedAuth) connErrors.push(authType === "basic" ? t("Şifre girin") : t("API anahtarı girin"));
  if (authType !== "none" && secret && meta.data && meta.data.secrets === false)
    connErrors.push(t("Sunucuda ES2ARC_SECRET_KEY yok: arayüzden şifre saklanamaz"));

  const pickErrors: string[] = [];
  if (!picked.length) pickErrors.push(t("En az bir aile seçin"));
  const names = picked.map((c) => c.srcName);
  for (const c of picked) {
    if (!ID_RE.test(c.srcName)) pickErrors.push(t("{s}: kaynak adı küçük harf, rakam, tire olmalı", { s: c.srcName || "?" }));
    if (names.filter((n) => n === c.srcName).length > 1 || existingNames.has(c.srcName)) pickErrors.push(t("{s}: kaynak adı tekrar ediyor", { s: c.srcName }));
    if (!c.ts) pickErrors.push(t("{s}: zaman alanı yok, arşivlenemez", { s: c.srcName }));
    if (!c.pat.trim()) pickErrors.push(t("{s}: desen boş", { s: c.srcName }));
  }

  return (
    <Stack>
      <Group justify="space-between">
        <Title order={3}>{mode === "existing" && tenantId ? t("Kaynak ekle: {id}", { id: tenantId }) : t("Yeni proje sihirbazı")}</Title>
        <Button variant="subtle" leftSection={<IconArrowLeft size={16} />} onClick={() => navigate("/tenants")}>{t("Projeler")}</Button>
      </Group>
      <Stepper active={step} onStepClick={(s) => s < step && step < 4 && setStep(s)} size="sm" allowNextStepsSelect={false}>
        <Stepper.Step label={t("Bağlantı")} description={t("ES ve kimlik")}>
          <ConnectStep {...{ mode, setMode, tenantId, setTenantId, tenantName, setTenantName, url, setUrl, authType, setAuthType,
            username, setUsername, secret, setSecret, verify, setVerify, savedAuth: !!savedAuth, tenants: tenants.data ?? [] }} />
          {connErrors.length > 0 && url && <List size="sm" c="dimmed" mt="sm">{connErrors.map((e) => <List.Item key={e}>{e}</List.Item>)}</List>}
          <ErrorAlert error={start.error} />
          {discovery.data?.status === "failed" && <Alert color="red" mt="sm" title={t("Keşif başarısız")}>{discovery.data.error}</Alert>}
          <Group mt="md">
            <Button leftSection={<IconPlugConnected size={16} />} disabled={connErrors.length > 0}
              loading={start.isPending || discovery.data?.status === "running"}
              onClick={() => { setJob(null); start.mutate(); }}>{t("Bağlan ve keşfet")}</Button>
            {discovery.data?.status === "running" && (
              <Text size="sm" c="dimmed"><Loader size="xs" mr={6} />{t("İndeksler, alanlar ve tarih aralıkları inceleniyor (büyük kümelerde 1-2 dk)…")}</Text>
            )}
          </Group>
        </Stepper.Step>

        <Stepper.Step label={t("İndeks aileleri")} description={t("ne arşivlenecek")}>
          {result && (
            <Stack>
              <ClusterInfo r={result} />
              <Text size="sm" c="dimmed">
                {t("İndeksler adlarındaki tarih atılarak uygulama ailelerine ayrıldı. Her seçili aile ayrı bir kaynak olur ve gün gün arşivlenir. Debug / test aileleri ve çok küçük aileler varsayılan olarak seçili değil.")}
              </Text>
              <FamilyList choices={choices} up={up} taken={takenBy} />
              {pickErrors.length > 0 && <List size="sm" c="red">{pickErrors.map((e) => <List.Item key={e}>{e}</List.Item>)}</List>}
              <Group>
                <Button variant="default" onClick={() => setStep(0)}>{t("Geri")}</Button>
                <Button disabled={pickErrors.length > 0} onClick={() => setStep(2)}>{t("Devam ({n} kaynak)", { n: picked.length })}</Button>
              </Group>
            </Stack>
          )}
        </Stepper.Step>

        <Stepper.Step label={t("Ayarlar")} description={t("öneriler")}>
          <SettingsStep {...{ picked, choices, up, mode, years, setYears, lock, setLock, esDeletes, setEsDeletes, esDays, setEsDays, notes, setNotes, result }} />
          <Group mt="md">
            <Button variant="default" onClick={() => setStep(1)}>{t("Geri")}</Button>
            <Button onClick={() => setStep(3)}>{t("Devam")}</Button>
          </Group>
        </Stepper.Step>

        <Stepper.Step label={t("Özet")} description={t("oluştur")}>
          <Stack>
            <Card withBorder>
              <Stack gap={6}>
                <Text>{mode === "new"
                  ? t("Yeni proje {id} ({name}), bucket arc-{id}", { id: tenantId, name: tenantName || tenantId })
                  : t("{id} projesine kaynak eklenecek", { id: tenantId })}</Text>
                <Text size="sm">{t("ES: {u}", { u: url })} · {authType === "none" ? t("kimlik yok")
                  : secret ? t("şifre katalogda şifreli saklanacak") : t("kayıtlı şifre kullanılacak")}</Text>
                {mode === "new" && <Text size="sm">{t("Arşivde {y} yıl · kilit: {l} · ES'ten silme: {d}", {
                  y: years, l: lock, d: esDeletes ? t("ES kendisi {n} günde siliyor", { n: esDays }) : t("ES silmiyor") })}</Text>}
              </Stack>
            </Card>
            <Table withTableBorder fz="sm">
              <Table.Thead><Table.Tr>
                <Table.Th>{t("Kaynak")}</Table.Th><Table.Th>{t("Desen")}</Table.Th><Table.Th>{t("Profil")}</Table.Th>
                <Table.Th ta="right">{t("ES'te")}</Table.Th><Table.Th ta="right">{t("Tahmini arşiv")}</Table.Th><Table.Th>{t("Deneme günü")}</Table.Th>
              </Table.Tr></Table.Thead>
              <Table.Tbody>{picked.map((c) => (
                <Table.Tr key={c.pattern}>
                  <Table.Td>{c.srcName}</Table.Td><Table.Td><Code>{c.pat}</Code></Table.Td><Table.Td>{c.prof}</Table.Td>
                  <Table.Td ta="right">{bytes(c.pri_bytes)}</Table.Td><Table.Td ta="right">~{bytes(c.archive_estimate)}</Table.Td>
                  <Table.Td>{c.day ? dateShort(c.day) : "–"}</Table.Td>
                </Table.Tr>))}</Table.Tbody>
            </Table>
            <Switch checked={runTests} onChange={(e) => setRunTests(e.currentTarget.checked)}
              label={t("Her kaynak için deneme günü aktar (ardından sıkıştır ve kilitle)")}
              description={t("Gece arşivleme kapalı oluşturulur; deneme sonuçlarını görünce bir sonraki adımda açarsınız.")} />
            <ErrorAlert error={apply.error} />
            <Group>
              <Button variant="default" onClick={() => setStep(2)}>{t("Geri")}</Button>
              <Button loading={apply.isPending} onClick={() => apply.mutate()}>{t("Oluştur")}</Button>
            </Group>
          </Stack>
        </Stepper.Step>

        <Stepper.Step label={t("Deneme")} description={t("sonuç ve başlat")}>
          {created && <TestStep created={created} sources={picked.map((c) => c.srcName)} />}
        </Stepper.Step>
      </Stepper>
    </Stack>
  );
}

function ConnectStep(p: {
  mode: "new" | "existing"; setMode: (m: "new" | "existing") => void; tenantId: string; setTenantId: (s: string) => void;
  tenantName: string; setTenantName: (s: string) => void; url: string; setUrl: (s: string) => void;
  authType: "basic" | "api_key" | "none"; setAuthType: (a: "basic" | "api_key" | "none") => void;
  username: string; setUsername: (s: string) => void; secret: string; setSecret: (s: string) => void;
  verify: boolean; setVerify: (b: boolean) => void; savedAuth: boolean; tenants: TenantSummary[];
}) {
  return (
    <Stack mt="md" maw={760}>
      <SegmentedControl w="fit-content" value={p.mode} onChange={(v) => { p.setMode(v as "new" | "existing"); p.setTenantId(""); }}
        data={[{ value: "new", label: t("Yeni proje") }, { value: "existing", label: t("Mevcut projeye kaynak ekle") }]} />
      {p.mode === "new" ? (
        <SimpleGrid cols={{ base: 1, sm: 2 }} style={ALIGN_BOTTOM}>
          <TextInput label={t("Proje kimliği")} description={t("küçük harf, rakam, tire; bucket adı arc-<kimlik> olur")} value={p.tenantId}
            onChange={(e) => p.setTenantId(e.currentTarget.value.toLowerCase())} required />
          <TextInput label={t("Görünen ad")} value={p.tenantName} onChange={(e) => p.setTenantName(e.currentTarget.value)} />
        </SimpleGrid>
      ) : (
        <Select label={t("Proje")} data={p.tenants.map((x) => ({ value: x.id, label: `${x.name} (${x.id})` }))}
          value={p.tenantId || null} onChange={(v) => p.setTenantId(v ?? "")} allowDeselect={false} />
      )}
      <TextInput label={t("ES adresi")} placeholder="http://localhost:9200" value={p.url} onChange={(e) => p.setUrl(e.currentTarget.value)} required />
      <SimpleGrid cols={{ base: 1, sm: 3 }} style={ALIGN_BOTTOM}>
        <Select label={t("Kimlik doğrulama")} allowDeselect={false} value={p.authType}
          onChange={(v) => p.setAuthType((v ?? "basic") as "basic" | "api_key" | "none")}
          data={[{ value: "basic", label: t("kullanıcı + şifre") }, { value: "api_key", label: t("API anahtarı") }, { value: "none", label: t("yok") }]} />
        {p.authType === "basic" && <TextInput label={t("Kullanıcı adı")} value={p.username} onChange={(e) => p.setUsername(e.currentTarget.value)} />}
        {p.authType !== "none" && (
          <PasswordInput label={p.authType === "basic" ? t("Şifre") : t("API anahtarı")} value={p.secret} autoComplete="new-password"
            placeholder={p.savedAuth ? t("boş bırakılırsa kayıtlı olan kullanılır") : undefined}
            onChange={(e) => p.setSecret(e.currentTarget.value)} />
        )}
      </SimpleGrid>
      <Switch label={t("TLS sertifikasını doğrula")} checked={p.verify} onChange={(e) => p.setVerify(e.currentTarget.checked)} />
      <Text size="xs" c="dimmed">
        {t("Şifre katalogda AES-GCM ile şifreli saklanır, arayüzde geri gösterilmez. Keşif yalnız okur: indeks listesi, alan yapısı, tarih aralıkları.")}
      </Text>
    </Stack>
  );
}

function ClusterInfo({ r }: { r: NonNullable<DiscoveryJob["result"]> }) {
  const c = r.cluster;
  return (
    <Card withBorder>
      <Group gap="lg">
        <Text size="sm">ES <b>{c.version}</b></Text>
        {c.health && <Badge color={c.health === "green" ? "teal" : c.health === "yellow" ? "yellow" : "red"} variant="light">{c.health}</Badge>}
        {c.nodes != null && <Text size="sm">{t("{n} düğüm", { n: c.nodes })}</Text>}
        {c.disk_total ? <Text size="sm">{t("disk {u} / {t} (%{p})", { u: bytes(c.disk_used), t: bytes(c.disk_total), p: Math.round(100 * (c.disk_used ?? 0) / c.disk_total) })}</Text> : null}
        <Text size="sm">{t("{n} aile", { n: r.families.length })}</Text>
      </Group>
      {c.warnings.map((w) => <Text key={w} size="sm" c="orange" mt={4}>⚠ {w}</Text>)}
    </Card>
  );
}

function StatusIcon({ f }: { f: DiscoveryFamily }) {
  if (f.status === "blocked") return <Tooltip label={t("Arşivlenemez")}><Badge color="red" variant="light" leftSection={<IconBan size={12} />}>{t("Arşivlenemez")}</Badge></Tooltip>;
  if (f.status === "warn") return <Badge color="yellow" variant="light" leftSection={<IconAlertTriangle size={12} />}>{t("{n} uyarı", { n: f.warnings.length })}</Badge>;
  return <Badge color="teal" variant="light" leftSection={<IconCheck size={12} />}>{t("Uygun")}</Badge>;
}

function FamilyList({ choices, up, taken }: { choices: Choice[]; up: (i: number, p: Partial<Choice>) => void; taken: Map<string, string> }) {
  return (
    <Accordion variant="separated" chevronPosition="left">
      {choices.map((c, i) => (
        <Accordion.Item key={c.pattern} value={c.pattern}>
          <Group wrap="nowrap" gap={0} pl="sm">
            <Checkbox checked={c.on} disabled={c.status === "blocked" || taken.has(c.pattern)} aria-label={c.pattern}
              onChange={(e) => up(i, { on: e.currentTarget.checked })} />
            <Accordion.Control>
              <Group justify="space-between" wrap="nowrap">
                <div style={{ minWidth: 0 }}>
                  <Group gap={6}>
                    <Text fw={600} size="sm">{c.srcName}</Text>
                    <Code fz="xs">{c.pat}</Code>
                    {taken.has(c.pattern) && <Badge size="xs" variant="outline" tt="none">{t("zaten kaynak: {s}", { s: taken.get(c.pattern) })}</Badge>}
                    {c.active && <Badge size="xs" variant="dot" color="teal">{t("aktif")}</Badge>}
                  </Group>
                  <Text size="xs" c="dimmed">
                    {t("{n} indeks · {g} · {d} belge · ES'te {b}", { n: c.index_count, g: t(GRAN[c.granularity] ?? c.granularity), d: num(c.docs), b: bytes(c.pri_bytes) })}
                    {c.first_day && ` · ${dateShort(c.first_day)} → ${dateShort(c.last_day)}`}
                  </Text>
                </div>
                <StatusIcon f={c} />
              </Group>
            </Accordion.Control>
          </Group>
          <Accordion.Panel>
            <Stack gap="sm">
              {c.blocked.map((w) => <Alert key={w} color="red" variant="light" p="xs">{w}</Alert>)}
              {c.warnings.map((w) => <Alert key={w} color="yellow" variant="light" p="xs">{w}</Alert>)}
              <SimpleGrid cols={{ base: 1, sm: 3 }} style={ALIGN_BOTTOM}>
                <TextInput label={t("Kaynak adı")} value={c.srcName} onChange={(e) => up(i, { srcName: e.currentTarget.value.toLowerCase() })} />
                <TextInput label={t("İndeks deseni")} value={c.pat} onChange={(e) => up(i, { pat: e.currentTarget.value })} />
                <Select label={t("Zaman alanı")} data={c.date_fields} value={c.ts || null} onChange={(v) => up(i, { ts: v ?? "" })}
                  disabled={!c.date_fields.length} placeholder={t("tarih alanı yok")} allowDeselect={false} />
              </SimpleGrid>
              <Text size="xs" c="dimmed">{t("Desene uyan indeksler ({n}): {list}", { n: c.index_count, list: c.indices.slice(0, 6).join(", ") + (c.index_count > 6 ? " …" : "") })}</Text>
              {Object.keys(c.fields).length > 0 && (
                <div>
                  <Text size="sm" fw={500}>{t("Bulunan çekirdek kolonlar (aramada süzülebilir)")}</Text>
                  <Group gap={6} mt={4}>{Object.entries(c.fields).map(([k, v]) => (
                    <Tooltip key={k} label={v.join(", ")}><Badge variant="light" tt="none">{k} ← {v[0]}</Badge></Tooltip>))}</Group>
                </div>
              )}
              {c.spill.length > 0 && (
                <Text size="xs" c="dimmed">{t("Taşan indeks örnekleri: {x}", { x: c.spill.slice(0, 3).map((s) => `${s.index} (${s.first} → ${s.last})`).join("; ") })}</Text>
              )}
              {c.sensitive.length > 0 && (
                <Text size="xs" c="dimmed">{t("Hassas olabilecek alanlar: {x}", { x: c.sensitive.slice(0, 12).join(", ") + (c.sensitive.length > 12 ? " …" : "") })}</Text>
              )}
            </Stack>
          </Accordion.Panel>
        </Accordion.Item>
      ))}
    </Accordion>
  );
}

function SettingsStep(p: {
  picked: Choice[]; choices: Choice[]; up: (i: number, patch: Partial<Choice>) => void; mode: "new" | "existing";
  years: number; setYears: (n: number) => void; lock: "none" | "governance" | "compliance"; setLock: (l: "none" | "governance" | "compliance") => void;
  esDeletes: boolean; setEsDeletes: (b: boolean) => void; esDays: number; setEsDays: (n: number) => void;
  notes: string; setNotes: (s: string) => void; result?: NonNullable<DiscoveryJob["result"]>;
}) {
  const est = p.picked.reduce((a, c) => a + c.archive_estimate, 0);
  const es = p.picked.reduce((a, c) => a + c.pri_bytes, 0);
  const sens = p.picked.reduce((a, c) => a + c.sensitive.length, 0);
  const skipped = p.choices.filter((c) => !c.on && c.status !== "blocked").length;
  const spill = p.picked.filter((c) => c.spill_count > 0).length;
  const anyIlm = p.picked.some((c) => c.ilm_policies.length);
  return (
    <Stack mt="md">
      <Card withBorder>
        <Text fw={600} mb={6}>{t("Öneriler")}</Text>
        <List size="sm" spacing={4}>
          <List.Item>{t("Seçilen {n} kaynak ES'te {es} tutuyor; arşivde tahminen ~{a} olur (ölçülen ~1/7 orana göre; gömülü belge çoksa daha da küçük).", { n: p.picked.length, es: bytes(es), a: bytes(est) })}</List.Item>
          <List.Item>{t("Gece arşivleme kapalı başlar: önce her kaynak için bir deneme günü aktarılır, sonucu görünce açarsınız. Açınca ES'teki en eski günden başlayarak geçmiş de arşivlenir.")}</List.Item>
          <List.Item>{t("ES'ten otomatik silme kapalı başlar. Geçmiş arşivlenip doğrulandıktan sonra ES bakımı ekranından açılabilir; her silmeden önce geri kurma sınavı yapılır.")}</List.Item>
          {anyIlm ? <List.Item>{t("Bazı indeksler ILM ile yönetiliyor; ES bu verileri kendisi siliyor. Saklama süresi ona göre ayarlandı, silinmeden önce arşivlenmeyen günler için uyarı verilir.")}</List.Item>
            : <List.Item>{t("Bu indekslere bağlı bir ILM silme kuralı yok: ES veriyi kendisi silmiyor, acele yok.")}</List.Item>}
          {spill > 0 && <List.Item>{t("{n} ailede indeks adı ile kayıt tarihleri tam örtüşmüyor; gün bazlı arşiv bunu doğru ayırır.", { n: spill })}</List.Item>}
          {sens > 0 && <List.Item c="orange">{t("Seçili ailelerde kişisel / gizli veri olabilecek {n} alan var; arşivde olduğu gibi saklanır. Arşive erişimi buna göre verin.", { n: sens })}</List.Item>}
          {skipped > 0 && <List.Item>{t("{n} aile seçilmedi (debug / test ya da çok küçük); istenirse sonra sihirbazla eklenebilir.", { n: skipped })}</List.Item>}
          <List.Item>{t("Okuma hızı günlük hacme göre önerildi: büyük ailelerde paralel dilim artar; üretim ES'ini yormamak için 429 gelirse okuma kendiliğinden yavaşlar.")}</List.Item>
        </List>
      </Card>

      {p.mode === "new" && (
        <SimpleGrid cols={{ base: 1, sm: 2 }} style={ALIGN_BOTTOM}>
          <NumberInput label={t("Arşivde saklama (yıl)")} min={1} max={50} value={p.years} onChange={(v) => p.setYears(Number(v) || 5)} />
          <Select label={t("WORM kilidi (S3 Object Lock)")} allowDeselect={false} value={p.lock}
            onChange={(v) => p.setLock((v ?? "governance") as "none" | "governance" | "compliance")}
            data={[
              { value: "governance", label: t("Governance — yetkili yönetici kaldırabilir (deneme için)") },
              { value: "compliance", label: t("Compliance — kimse kaldıramaz (yasal saklama)") },
              { value: "none", label: t("Kapalı") },
            ]} />
          <Switch label={t("ES bu veriyi saklama süresi sonunda siliyor (ILM)")} checked={p.esDeletes}
            onChange={(e) => p.setEsDeletes(e.currentTarget.checked)} />
          {p.esDeletes && <NumberInput label={t("ES'te kalma (gün)")} min={1} value={p.esDays} onChange={(v) => p.setEsDays(Number(v) || 90)} />}
          <Textarea label={t("Notlar")} autosize minRows={2} value={p.notes} onChange={(e) => p.setNotes(e.currentTarget.value)} style={{ gridColumn: "1 / -1" }} />
        </SimpleGrid>
      )}
      {p.lock === "compliance" && p.mode === "new" && <Alert color="red">{t("Compliance kilidi süre dolana kadar hiçbir şekilde kaldırılamaz; deneme verisinde kullanmayın.")}</Alert>}

      <Table withTableBorder fz="sm">
        <Table.Thead><Table.Tr>
          <Table.Th>{t("Kaynak")}</Table.Th><Table.Th>{t("Profil")}</Table.Th><Table.Th>{t("Günlük hacim")}</Table.Th>
          <Table.Th>{t("Paralel okuma")}</Table.Th><Table.Th>{t("Paket boyutu")}</Table.Th><Table.Th>{t("Deneme günü")}</Table.Th>
        </Table.Tr></Table.Thead>
        <Table.Tbody>{p.choices.map((c, i) => c.on && (
          <Table.Tr key={c.pattern}>
            <Table.Td>{c.srcName}</Table.Td>
            <Table.Td><Select size="xs" w={110} data={["serilog", "ecs", "generic"]} value={c.prof} allowDeselect={false} onChange={(v) => p.up(i, { prof: v ?? c.prof })} /></Table.Td>
            <Table.Td>{t("~{b}/gün", { b: bytes(c.settings.bytes_per_day) })}</Table.Td>
            <Table.Td><NumberInput size="xs" w={80} min={1} max={16} value={c.slices} onChange={(v) => p.up(i, { slices: Math.max(1, Number(v) || 1) })} /></Table.Td>
            <Table.Td><NumberInput size="xs" w={100} min={50} max={10000} step={500} value={c.batch} onChange={(v) => p.up(i, { batch: Math.max(50, Number(v) || 500) })} /></Table.Td>
            <Table.Td><TextInput size="xs" w={120} placeholder="YYYY-MM-DD" value={c.day} onChange={(e) => p.up(i, { day: e.currentTarget.value.trim() })} /></Table.Td>
          </Table.Tr>))}</Table.Tbody>
      </Table>
    </Stack>
  );
}

function TestStep({ created, sources }: { created: { tenant: string; tasks: { source: string; day: string; task_id: number }[] }; sources: string[] }) {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [backfill, setBackfill] = useState(true);
  const ids = created.tasks.map((x) => x.task_id);
  const exports = useQuery({
    queryKey: ["wizard-tasks", ids],
    enabled: ids.length > 0,
    queryFn: () => Promise.all(ids.map((id) => api.get<Task>(`/api/tasks/${id}`))),
    refetchInterval: 5000,
  });
  const follow = (exports.data ?? []).map((x) => x.results?.[0]?.followup_task).filter((x): x is number => !!x);
  const recompacts = useQuery({
    queryKey: ["wizard-follow", follow],
    enabled: follow.length > 0,
    queryFn: () => Promise.all(follow.map((id) => api.get<Task>(`/api/tasks/${id}`))),
    refetchInterval: 5000,
  });
  const fin = (s?: string) => !!s && !["queued", "running", "paused"].includes(s);
  const rcBy = new Map((recompacts.data ?? []).map((r) => [r.source_name, r]));
  const allDone = (exports.data ?? []).every((x) => fin(x.status) && (!x.results?.[0]?.followup_task || fin(rcBy.get(x.source_name)?.status)));

  const enable = useMutation({
    mutationFn: async () => {
      const cfg = await api.get<TenantConfig>(`/api/tenants/${created.tenant}`);
      for (const s of cfg.sources) {
        if (sources.includes(s.name)) s.schedule = { ...s.schedule, enabled: true, backfill_all: backfill };
      }
      return api.put(`/api/tenants/${created.tenant}`, cfg);
    },
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("Gece arşivleme açıldı") });
      qc.invalidateQueries({ queryKey: ["tenants"] });
      navigate("/tenants");
    },
  });

  return (
    <Stack mt="md">
      <Alert color="teal" variant="light">{t("Kaynaklar oluşturuldu. Deneme aktarımları iş kuyruğunda; bitince sonuçlar burada görünür.")}</Alert>
      {ids.length > 0 && (
        <Table withTableBorder fz="sm">
          <Table.Thead><Table.Tr>
            <Table.Th>{t("Kaynak")}</Table.Th><Table.Th>{t("Gün")}</Table.Th><Table.Th>{t("Aktarım")}</Table.Th>
            <Table.Th ta="right">{t("Kayıt")}</Table.Th><Table.Th ta="right">{t("İlk yazım")}</Table.Th>
            <Table.Th>{t("Sıkıştırma + kilit")}</Table.Th><Table.Th ta="right">{t("Arşivde")}</Table.Th>
          </Table.Tr></Table.Thead>
          <Table.Tbody>{created.tasks.map((ct) => {
            const ex = exports.data?.find((x) => x.id === ct.task_id);
            const r = ex?.results?.[0];
            const rc = rcBy.get(ct.source);
            const rr = rc?.results?.[0];
            return (
              <Table.Tr key={ct.task_id}>
                <Table.Td>{ct.source}</Table.Td><Table.Td>{dateShort(ct.day)}</Table.Td>
                <Table.Td>{ex ? <StatusBadge status={r?.status ?? ex.status} /> : <Loader size="xs" />}{r?.error && <Text size="xs" c="red">{r.error}</Text>}</Table.Td>
                <Table.Td ta="right">{num(r?.rows)}</Table.Td><Table.Td ta="right">{bytes(r?.bytes)}</Table.Td>
                <Table.Td>{rc ? <StatusBadge status={rr?.status ?? rc.status} /> : r?.followup_task ? <Loader size="xs" /> : "–"}{rr?.error && <Text size="xs" c="red">{rr.error}</Text>}</Table.Td>
                <Table.Td ta="right">{bytes(rr?.bytes)}</Table.Td>
              </Table.Tr>
            );
          })}</Table.Tbody>
        </Table>
      )}
      <Card withBorder>
        <Stack gap="xs">
          <Text fw={600}>{t("Gece arşivlemeyi aç")}</Text>
          <Text size="sm" c="dimmed">{t("Pencere 01:00-06:00 (hafta sonu tüm gün). Önce dün, kalan sürede ES'teki eski günler aktarılır; her gün sıkıştırılıp kilitlenir.")}</Text>
          <Checkbox checked={backfill} onChange={(e) => setBackfill(e.currentTarget.checked)}
            label={t("Geçmişi de arşivle (ES'teki en eski günden başla)")} />
          {!allDone && ids.length > 0 && <Text size="sm" c="dimmed">{t("Deneme aktarımları bitmeden de açabilirsiniz; ama önce sonucu görmeniz önerilir.")}</Text>}
          <ErrorAlert error={enable.error} />
          <Group>
            <Button loading={enable.isPending} onClick={() => enable.mutate()}>{t("{n} kaynak için aç", { n: sources.length })}</Button>
            <Button variant="default" onClick={() => navigate("/tenants")}>{t("Şimdilik kapalı kalsın")}</Button>
            <Anchor size="sm" onClick={() => navigate("/tasks")}>{t("İşler ekranı")}</Anchor>
          </Group>
        </Stack>
      </Card>
    </Stack>
  );
}
