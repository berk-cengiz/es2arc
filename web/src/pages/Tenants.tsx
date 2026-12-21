import { useEffect, useState } from "react";
import {
  Accordion, Alert, Badge, Button, Card, Divider, Drawer, Group, JsonInput, NumberInput, PasswordInput, SegmentedControl,
  Select, SimpleGrid, Stack, Switch, TagsInput, Text, Textarea, TextInput, Title,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { IconEdit, IconPlus, IconWand } from "@tabler/icons-react";
import { useNavigate } from "react-router-dom";
import { api, type SourceConfig, type TenantConfig } from "../api";
import { ErrorAlert, useTenants } from "../components";
import { t } from "../i18n";

// Açıklamalı ve açıklamasız alanlar yan yana olunca kutular aynı hizada kalsın.
const ALIGN_BOTTOM = { alignItems: "end" } as const;

const SORT_COLUMNS = ["ts", "src_ip", "user", "url", "app", "host", "level", "action", "status", "trace_id", "es_index"];
const BLOB_KINDS = ["png", "jpeg", "gif", "pdf", "zip", "gzip", "der", "html", "xml", "riff", "bin"];

const newSource = (): SourceConfig => ({
  name: "", url: "", auth: { type: "none" }, indices: "", timestamp_field: "@timestamp", profile: "ecs", fields: {},
  verify_certs: true, ca_certs: null, batch_size: 5000, throttle_ms: 0, max_retries: 8, rows_per_file: 500000,
  max_file_mb: 512, blobs: { mode: "note", when: "recompact", keep_kinds: [], min_length: 200 }, sort_by: ["src_ip", "user", "ts"],
  parallel_slices: 1, recompact_level: 12, recompact_workers: 6,
  schedule: { enabled: false, window_start: "01:00", window_end: "06:00", timezone: "Europe/Istanbul",
    weekend_start: null, weekend_end: null, weekly_deep_verify: true, deep_verify_sample: 7 },
  maintenance: { auto_delete: false, grace_days: 7 },
});

const newTenant = (): TenantConfig => ({
  id: "", name: "", notes: "",
  storage: { endpoint: "", region: "us-east-1", bucket: "", prefix: "", access_key_env: "", secret_key_env: "" },
  retention: { es_days: 90, es_deletes: true, archive_years: 5, lock: "governance" },
  sources: [newSource()],
});

export function TenantsPage() {
  const tenants = useTenants();
  const [editing, setEditing] = useState<string | null>(null); // "" = yeni
  const navigate = useNavigate();

  return (
    <Stack>
      <Group justify="space-between">
        <Title order={3}>{t("Projeler ve kaynaklar")}</Title>
        <Group gap="xs">
          <Button variant="default" leftSection={<IconPlus size={16} />} onClick={() => setEditing("")}>{t("Elle tanımla")}</Button>
          <Button leftSection={<IconWand size={16} />} onClick={() => navigate("/tenants/wizard")}>{t("Yeni proje (sihirbaz)")}</Button>
        </Group>
      </Group>
      <ErrorAlert error={tenants.error} />
      <SimpleGrid cols={{ base: 1, md: 2, lg: 3 }}>
        {(tenants.data ?? []).map((tn) => (
          <Card key={tn.id} withBorder>
            <Group justify="space-between" mb="xs">
              <div>
                <Text fw={600}>{tn.name}</Text>
                <Text size="xs" c="dimmed">{tn.id} · bucket {tn.bucket}</Text>
              </div>
              <Group gap={4}>
                <Button size="xs" variant="subtle" leftSection={<IconWand size={14} />}
                  onClick={() => navigate(`/tenants/wizard?tenant=${encodeURIComponent(tn.id)}`)}>{t("Kaynak ekle")}</Button>
                <Button size="xs" variant="light" leftSection={<IconEdit size={14} />} onClick={() => setEditing(tn.id)}>{t("Düzenle")}</Button>
              </Group>
            </Group>
            <Text size="sm">{t("ES'te {a} gün · arşivde {b} yıl", { a: tn.es_days, b: tn.archive_years })}</Text>
            <Group gap={4} mt="xs">{tn.source_names.map((s) => <Badge key={s} variant="light">{s}</Badge>)}</Group>
            {tn.notes && (
              <Text size="sm" c="dimmed" mt="sm" lineClamp={4} style={{ whiteSpace: "pre-wrap" }} title={tn.notes}>{tn.notes}</Text>
            )}
          </Card>
        ))}
      </SimpleGrid>
      <TenantEditor id={editing} onClose={() => setEditing(null)} />
    </Stack>
  );
}

function TenantEditor({ id, onClose }: { id: string | null; onClose: () => void }) {
  const qc = useQueryClient();
  const isNew = id === "";
  const existing = useQuery({
    queryKey: ["tenant", id],
    enabled: !!id,
    queryFn: () => api.get<TenantConfig>(`/api/tenants/${id}`),
  });
  const [cfg, setCfg] = useState<TenantConfig | null>(null);
  const [lockedSources, setLockedSources] = useState<string[]>([]);
  const [fieldsText, setFieldsText] = useState<Record<number, string>>({});

  useEffect(() => {
    if (id === null) { setCfg(null); return; }
    const base = isNew ? newTenant() : existing.data;
    if (base) {
      setCfg(structuredClone(base));
      setLockedSources(isNew ? [] : base.sources.map((s) => s.name));
      setFieldsText(Object.fromEntries(base.sources.map((s, i) => [i, JSON.stringify(s.fields, null, 2)])));
    }
  }, [id, isNew, existing.data]);

  const save = useMutation({
    mutationFn: () => {
      const body = structuredClone(cfg!);
      body.sources.forEach((s, i) => {
        try {
          s.fields = JSON.parse(fieldsText[i] || "{}");
        } catch {
          throw new Error(t("{s}: alan eşlemesi geçerli JSON değil", { s: s.name || t("yeni kaynak") }));
        }
      });
      body.storage.endpoint = body.storage.endpoint || null;
      return isNew ? api.post("/api/tenants", body) : api.put(`/api/tenants/${id}`, body);
    },
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("Kaydedildi") });
      qc.invalidateQueries({ queryKey: ["tenants"] });
      qc.invalidateQueries({ queryKey: ["tenant", id] });
      qc.invalidateQueries({ queryKey: ["summary"] });
      onClose();
    },
  });

  const up = (fn: (c: TenantConfig) => void) => setCfg((c) => { const n = structuredClone(c!); fn(n); return n; });
  const upSrc = (i: number, fn: (s: SourceConfig) => void) => up((c) => fn(c.sources[i]));
  const str = (v: string | null | undefined) => v ?? "";

  return (
    <Drawer opened={id !== null} onClose={onClose} position="right" size="xl"
      title={<Title order={4}>{isNew ? t("Yeni proje") : t("Proje: {id}", { id })}</Title>}>
      <ErrorAlert error={existing.error} />
      {cfg && (
        <Stack>
          <Alert color="blue" variant="light">
            {t("ES şifreleri katalogda şifreli saklanır: kayıtlı kaynakta \"Şifreyi değiştir\" ile girilir (yeni kaynak için sihirbazı kullanın). Depolama anahtarları ve eski kaynaklar için *_env alanlarına sunucudaki ortam değişkeninin adı yazılır.")}
          </Alert>
          <SimpleGrid cols={2} style={ALIGN_BOTTOM}>
            <TextInput label={t("Proje kimliği")} description={t("küçük harf, rakam, tire; sonradan değişmez")} value={cfg.id}
              disabled={!isNew} onChange={(e) => up((c) => { c.id = e.currentTarget.value.toLowerCase(); })} required />
            <TextInput label={t("Görünen ad")} value={cfg.name} onChange={(e) => up((c) => { c.name = e.currentTarget.value; })} required />
          </SimpleGrid>
          <Textarea label={t("Notlar")} description={t("Serbest metin: sorumlu kişi, bağlam, yapılacaklar… Arşivlemeyi etkilemez.")}
            autosize minRows={3} maxRows={12} maxLength={10000} value={cfg.notes ?? ""}
            onChange={(e) => { const v = e.currentTarget.value; up((c) => { c.notes = v; }); }} />

          <Divider label={t("Depolama (S3 / MinIO)")} labelPosition="left" />
          <SimpleGrid cols={2} style={ALIGN_BOTTOM}>
            <TextInput label={t("Uç nokta")} description={t("MinIO adresi; AWS S3 için boş")} value={str(cfg.storage.endpoint)}
              onChange={(e) => up((c) => { c.storage.endpoint = e.currentTarget.value; })} />
            <TextInput label={t("Bölge")} value={cfg.storage.region} onChange={(e) => up((c) => { c.storage.region = e.currentTarget.value; })} />
            <TextInput label="Bucket" value={cfg.storage.bucket} required onChange={(e) => up((c) => { c.storage.bucket = e.currentTarget.value; })} />
            <TextInput label={t("Önek (opsiyonel)")} value={cfg.storage.prefix} onChange={(e) => up((c) => { c.storage.prefix = e.currentTarget.value; })} />
            <TextInput label={t("Erişim anahtarı ortam değişkeni")} value={str(cfg.storage.access_key_env)}
              onChange={(e) => up((c) => { c.storage.access_key_env = e.currentTarget.value || null; })} />
            <TextInput label={t("Gizli anahtar ortam değişkeni")} value={str(cfg.storage.secret_key_env)}
              onChange={(e) => up((c) => { c.storage.secret_key_env = e.currentTarget.value || null; })} />
          </SimpleGrid>

          <Divider label={t("Saklama")} labelPosition="left" />
          <SimpleGrid cols={2} style={ALIGN_BOTTOM}>
            <NumberInput label={t("ES'te kalma (gün)")} min={1} value={cfg.retention.es_days} onChange={(v) => up((c) => { c.retention.es_days = Number(v) || 1; })} />
            <NumberInput label={t("Arşivde saklama (yıl)")} min={1} value={cfg.retention.archive_years} onChange={(v) => up((c) => { c.retention.archive_years = Number(v) || 1; })} />
          </SimpleGrid>
          <Switch label={t("Saklama süresi dolan günler arşivden silinsin")}
            description={t("Gün + saklama yılı + 30 gün sonra günün dosyaları arşivden silinir; katalogda 'süresi doldu' izi kalır. Kilit uzatılmışsa silinmez.")}
            checked={cfg.retention.delete_expired ?? true}
            onChange={(e) => { const on = e.currentTarget.checked; up((c) => { c.retention.delete_expired = on; }); }} />
          <Switch label={t("ES bu veriyi saklama süresi sonunda siliyor (ILM)")}
            description={t("Açıksa, ES'ten silinmesine 7 günden az kalan ve arşivlenmemiş günler için uyarı verilir (ES'te gerçekten veri olan günler).")}
            checked={cfg.retention.es_deletes ?? true}
            onChange={(e) => { const on = e.currentTarget.checked; up((c) => { c.retention.es_deletes = on; }); }} />
          <Select label={t("WORM kilidi (S3 Object Lock)")} allowDeselect={false} value={cfg.retention.lock ?? "none"}
            onChange={(v) => up((c) => { c.retention.lock = (v ?? "none") as TenantConfig["retention"]["lock"]; })}
            description={t("Recompact'tan sonra her gün saklama süresi boyunca kilitlenir. Bucket Object Lock açık oluşturulmuş olmalı.")}
            data={[
              { value: "none", label: t("Kapalı") },
              { value: "governance", label: t("Governance — yetkili yönetici kaldırabilir (deneme için)") },
              { value: "compliance", label: t("Compliance — kimse kaldıramaz (yasal saklama)") },
            ]} />
          {cfg.retention.lock === "compliance" && (
            <Alert color="red">{t("Compliance kilidi süre dolana kadar hiçbir şekilde kaldırılamaz; deneme verisinde kullanmayın.")}</Alert>
          )}

          <Group justify="space-between">
            <Divider label={t("Kaynaklar (ES cluster'ları)")} labelPosition="left" style={{ flex: 1 }} />
            <Button size="xs" variant="light" leftSection={<IconPlus size={14} />}
              onClick={() => { up((c) => { c.sources.push(newSource()); }); setFieldsText((f) => ({ ...f, [cfg.sources.length]: "{}" })); }}>
              {t("Kaynak ekle")}
            </Button>
          </Group>
          <ConnectionSchedules cfg={cfg} up={up} />
          <Accordion variant="separated" multiple defaultValue={isNew ? ["0"] : []}>
            {cfg.sources.map((s, i) => {
              const locked = lockedSources.includes(s.name);
              return (
                <Accordion.Item key={i} value={String(i)}>
                  <Accordion.Control>
                    <Group gap="xs"><Text fw={500}>{s.name || t("yeni kaynak")}</Text><Text size="xs" c="dimmed">{s.url} {s.indices}</Text></Group>
                  </Accordion.Control>
                  <Accordion.Panel>
                    <Stack gap="sm">
                      <SimpleGrid cols={2} style={ALIGN_BOTTOM}>
                        <TextInput label={t("Kaynak adı")} value={s.name} disabled={locked} required
                          description={locked ? t("arşivde kullanılıyor, değişmez") : t("küçük harf, rakam, tire")}
                          onChange={(e) => upSrc(i, (x) => { x.name = e.currentTarget.value.toLowerCase(); })} />
                        <TextInput label={t("ES adresi")} placeholder={t("https://es.ornek:9200")} value={s.url} required
                          onChange={(e) => upSrc(i, (x) => { x.url = e.currentTarget.value; })} />
                        <TextInput label={t("İndeks deseni")} placeholder="logs-proja-*" value={s.indices} required
                          onChange={(e) => upSrc(i, (x) => { x.indices = e.currentTarget.value; })} />
                        <TextInput label={t("Zaman alanı")} value={s.timestamp_field}
                          onChange={(e) => upSrc(i, (x) => { x.timestamp_field = e.currentTarget.value; })} />
                        <Select label={t("Alan profili")} data={["ecs", "serilog", "generic"]} value={s.profile} allowDeselect={false}
                          onChange={(v) => upSrc(i, (x) => { x.profile = v ?? "ecs"; })} />
                        <Select label={t("Kimlik doğrulama")} allowDeselect={false} value={s.auth.type}
                          data={[{ value: "none", label: t("yok") }, { value: "basic", label: t("kullanıcı + şifre") }, { value: "api_key", label: t("API anahtarı") }]}
                          onChange={(v) => upSrc(i, (x) => { x.auth = { type: (v ?? "none") as SourceConfig["auth"]["type"] }; })} />
                        {s.auth.type === "basic" && (
                          <>
                            <TextInput label={t("ES kullanıcı adı")} value={str(s.auth.username)} onChange={(e) => upSrc(i, (x) => { x.auth.username = e.currentTarget.value; })} />
                            {s.auth.password_secret ? <Text size="sm" c="dimmed">{t("Şifre katalogda şifreli kayıtlı")}</Text>
                              : <TextInput label={t("Şifre ortam değişkeni")} value={str(s.auth.password_env)} onChange={(e) => upSrc(i, (x) => { x.auth.password_env = e.currentTarget.value; })} />}
                          </>
                        )}
                        {s.auth.type === "api_key" && (s.auth.api_key_secret ? <Text size="sm" c="dimmed">{t("API anahtarı katalogda şifreli kayıtlı")}</Text>
                          : <TextInput label={t("API anahtarı ortam değişkeni")} value={str(s.auth.api_key_env)} onChange={(e) => upSrc(i, (x) => { x.auth.api_key_env = e.currentTarget.value; })} />)}
                        {locked && s.auth.type !== "none" && <EsSecretChange tenant={cfg.id} url={s.url} kind={s.auth.type === "basic" ? "password" : "api_key"} />}
                      </SimpleGrid>
                      <Switch label={t("TLS sertifikasını doğrula")} checked={s.verify_certs} onChange={(e) => upSrc(i, (x) => { x.verify_certs = e.currentTarget.checked; })} />

                      <Text size="sm" fw={600} mt="xs">{t("Belgeler ve sıkıştırma")}</Text>
                      <SegmentedControl value={s.blobs.mode} onChange={(v) => upSrc(i, (x) => { x.blobs.mode = v as "note" | "keep"; })}
                        data={[{ value: "note", label: t("Gömülü belgeleri nota çevir") }, { value: "keep", label: t("Olduğu gibi sakla") }]} />
                      {s.blobs.mode === "note" && (
                        <SegmentedControl size="xs" value={s.blobs.when ?? "recompact"}
                          onChange={(v) => upSrc(i, (x) => { x.blobs.when = v as "export" | "recompact"; })}
                          data={[{ value: "recompact", label: t("Notu sıkıştırmada yap (aktarım hızlı)") }, { value: "export", label: t("Notu aktarımda yap") }]} />
                      )}
                      {s.blobs.mode === "note" && (
                        <TagsInput label={t("Yine de olduğu gibi saklanacak türler")} data={BLOB_KINDS} value={s.blobs.keep_kinds}
                          onChange={(v) => upSrc(i, (x) => { x.blobs.keep_kinds = v; })} />
                      )}
                      <TagsInput label={t("Dosya içi sıralama")} description={t("ilk kolonlar en hızlı aranır; src_ip, user, ts önerilir")}
                        data={SORT_COLUMNS} value={s.sort_by} onChange={(v) => upSrc(i, (x) => { x.sort_by = v; })} />

                      <Text size="sm" fw={600} mt="xs">{t("Otomatik arşivleme")}</Text>
                      <Switch label={t("Her gece arşivle (önce dün, kalan sürede ES'teki eski günler; ardından sıkıştır ve kilitle)")}
                        checked={s.schedule?.enabled ?? false}
                        onChange={(e) => { const on = e.currentTarget.checked; upSrc(i, (x) => { x.schedule = { ...x.schedule, enabled: on }; }); }} />
                      {s.schedule?.enabled && (
                        <SimpleGrid cols={3} style={ALIGN_BOTTOM}>
                          <TextInput label={t("Başlangıç")} placeholder="01:00" value={s.schedule.window_start}
                            onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.schedule.window_start = v; }); }} />
                          <TextInput label={t("Bitiş")} placeholder="06:00" value={s.schedule.window_end}
                            onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.schedule.window_end = v; }); }} />
                          <Select label={t("Saat dilimi")} allowDeselect={false} value={s.schedule.timezone} searchable
                            data={["Europe/Istanbul", "UTC", "Europe/Berlin", "Europe/London"]}
                            onChange={(v) => upSrc(i, (x) => { x.schedule.timezone = v ?? "Europe/Istanbul"; })} />
                        </SimpleGrid>
                      )}
                      {s.schedule?.enabled && (
                        <SimpleGrid cols={3} style={ALIGN_BOTTOM}>
                          <TextInput label={t("Hafta sonu başlangıç")} placeholder={t("hafta içi ile aynı")} value={s.schedule.weekend_start ?? ""}
                            onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.schedule.weekend_start = v || null; }); }} />
                          <TextInput label={t("Hafta sonu bitiş")} placeholder="23:59" value={s.schedule.weekend_end ?? ""}
                            onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.schedule.weekend_end = v || null; }); }} />
                          <Button variant="light" size="sm" onClick={() => upSrc(i, (x) => { x.schedule.weekend_start = "00:00"; x.schedule.weekend_end = "23:59"; })}>
                            {t("Hafta sonu tüm gün")}
                          </Button>
                        </SimpleGrid>
                      )}
                      {s.schedule?.enabled && (
                        <SimpleGrid cols={3} style={ALIGN_BOTTOM}>
                          <TextInput label={t("Mesai başlangıç")} placeholder={t("yok")} value={s.schedule.peak_start ?? ""}
                            onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.schedule.peak_start = v || null; }); }} />
                          <TextInput label={t("Mesai bitiş")} placeholder={t("yok")} value={s.schedule.peak_end ?? ""}
                            onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.schedule.peak_end = v || null; }); }} />
                          <NumberInput label={t("Mesaide en fazla dilim")} min={1} max={16} value={s.schedule.peak_slices ?? 1}
                            onChange={(v) => upSrc(i, (x) => { x.schedule.peak_slices = Math.max(1, Number(v) || 1); })} />
                        </SimpleGrid>
                      )}
                      {s.schedule?.enabled && (
                        <Switch label={t("İlk geçiş: ES'teki en eski günden başla (yalnız son 'ES'te kalma' günleri değil, ES'teki tüm veri)")}
                          checked={s.schedule.backfill_all ?? false}
                          onChange={(e) => { const on = e.currentTarget.checked; upSrc(i, (x) => { x.schedule.backfill_all = on; }); }} />
                      )}
                      {s.schedule?.enabled && (
                        <Group align="flex-end">
                          <Switch label={t("Haftalık derin doğrulama (pazar, rastgele günler SHA-256 ile)")}
                            checked={s.schedule.weekly_deep_verify ?? true}
                            onChange={(e) => { const on = e.currentTarget.checked; upSrc(i, (x) => { x.schedule.weekly_deep_verify = on; }); }} />
                          <NumberInput size="xs" w={120} label={t("Örnek gün")} min={1} max={60}
                            value={s.schedule.deep_verify_sample ?? 7}
                            onChange={(v) => upSrc(i, (x) => { x.schedule.deep_verify_sample = Math.max(1, Number(v) || 7); })} />
                        </Group>
                      )}
                      <Text size="xs" c="dimmed">{t("Pencere yalnızca yeni aktarımın başlama saatini sınırlar; ES 429 dönerse okuma kendiliğinden yavaşlar.")}</Text>

                      <Text size="sm" fw={600} mt="xs">{t("ES bakımı (silme)")}</Text>
                      <Group align="flex-end">
                        <Switch label={t("Arşivlenip doğrulanan (WORM açıksa kilitlenen) indeksleri ES'ten otomatik sil")}
                          checked={s.maintenance?.auto_delete ?? false}
                          onChange={(e) => { const on = e.currentTarget.checked; upSrc(i, (x) => { x.maintenance = { grace_days: 7, ...x.maintenance, auto_delete: on }; }); }} />
                        <NumberInput size="xs" w={160} label={t("Bekleme (gün)")} min={0} max={365}
                          value={s.maintenance?.grace_days ?? 7}
                          onChange={(v) => upSrc(i, (x) => { x.maintenance = { auto_delete: false, ...x.maintenance, grace_days: Math.max(0, Number(v) || 0) }; })} />
                      </Group>
                      <Text size="xs" c="dimmed">{t("Yalnızca saklama süresini aşmış, aktif olmayan ve bütün günleri arşivde doğrulanmış indeksler silinir. Elle silme: ES bakımı ekranı.")}</Text>

                      <Text size="sm" fw={600} mt="xs">{t("Geri yazma hedefleri")}</Text>
                      <Text size="xs" c="dimmed">{t("Arşivden geri yazarken kaynağın kendi ES'i her zaman seçilebilir; buraya başka ES'ler eklenir. Şifre yerine .env'deki değişkenin adı girilir.")}</Text>
                      {(s.restore_targets ?? []).map((rt, k) => (
                        <Card key={k} withBorder padding="sm">
                          <SimpleGrid cols={2} style={ALIGN_BOTTOM}>
                            <TextInput label={t("Hedef adı")} value={rt.name} required description={t("küçük harf, rakam, tire")}
                              onChange={(e) => { const v = e.currentTarget.value.toLowerCase(); upSrc(i, (x) => { x.restore_targets![k].name = v; }); }} />
                            <TextInput label={t("ES adresi")} placeholder={t("https://es.ornek:9200")} value={rt.url} required
                              onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.restore_targets![k].url = v; }); }} />
                            <Select label={t("Kimlik doğrulama")} allowDeselect={false} value={rt.auth.type}
                              data={[{ value: "none", label: t("yok") }, { value: "basic", label: t("kullanıcı + şifre") }, { value: "api_key", label: t("API anahtarı") }]}
                              onChange={(v) => upSrc(i, (x) => { x.restore_targets![k].auth = { type: (v ?? "none") as SourceConfig["auth"]["type"] }; })} />
                            {rt.auth.type === "basic" && (
                              <>
                                <TextInput label={t("ES kullanıcı adı")} value={str(rt.auth.username)}
                                  onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.restore_targets![k].auth.username = v; }); }} />
                                <TextInput label={t("Şifre ortam değişkeni")} value={str(rt.auth.password_env)}
                                  onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.restore_targets![k].auth.password_env = v; }); }} />
                              </>
                            )}
                            {rt.auth.type === "api_key" && (
                              <TextInput label={t("API anahtarı ortam değişkeni")} value={str(rt.auth.api_key_env)}
                                onChange={(e) => { const v = e.currentTarget.value; upSrc(i, (x) => { x.restore_targets![k].auth.api_key_env = v; }); }} />
                            )}
                          </SimpleGrid>
                          <Group justify="space-between" mt="xs">
                            <Switch label={t("TLS sertifikasını doğrula")} checked={rt.verify_certs}
                              onChange={(e) => { const on = e.currentTarget.checked; upSrc(i, (x) => { x.restore_targets![k].verify_certs = on; }); }} />
                            <Button size="xs" color="red" variant="subtle"
                              onClick={() => upSrc(i, (x) => { x.restore_targets = (x.restore_targets ?? []).filter((_, j) => j !== k); })}>{t("Kaldır")}</Button>
                          </Group>
                        </Card>
                      ))}
                      <Button size="xs" variant="light" leftSection={<IconPlus size={14} />} w="fit-content"
                        onClick={() => upSrc(i, (x) => { x.restore_targets = [...(x.restore_targets ?? []), { name: "", url: "", verify_certs: true, auth: { type: "none" } }]; })}>
                        {t("Hedef ekle")}
                      </Button>

                      <Text size="sm" fw={600} mt="xs">{t("ES okuma hızı")}</Text>
                      <SimpleGrid cols={2} style={ALIGN_BOTTOM}>
                        <NumberInput label={t("Paralel okuma (dilim)")} description={t("Her dilim ayrı CPU ve ES'e ayrı eşzamanlı istek")}
                          min={1} max={16} value={s.parallel_slices ?? 1}
                          onChange={(v) => upSrc(i, (x) => { x.parallel_slices = Math.max(1, Number(v) || 1); })} />
                        <NumberInput label={t("Sıkıştırma seviyesi (zstd)")} description={t("12 önerilir; 19 ~%10 küçük ama ~8 kat yavaş")}
                          min={1} max={22} value={s.recompact_level ?? 12}
                          onChange={(v) => upSrc(i, (x) => { x.recompact_level = Math.min(22, Math.max(1, Number(v) || 12)); })} />
                        <NumberInput label={t("Paralel sıkıştırma (süreç)")} description={t("Aynı anda yeniden yazılan dosya; her süreç ~1,5 GB bellek")}
                          min={1} max={16} value={s.recompact_workers ?? 6}
                          onChange={(v) => upSrc(i, (x) => { x.recompact_workers = Math.min(16, Math.max(1, Number(v) || 6)); })} />
                      </SimpleGrid>
                      <SimpleGrid cols={3} style={ALIGN_BOTTOM}>
                        <NumberInput label={t("Paket boyutu")} min={50} value={s.batch_size} onChange={(v) => upSrc(i, (x) => { x.batch_size = Number(v) || 500; })} />
                        <NumberInput label={t("İstekler arası bekleme (ms)")} min={0} value={s.throttle_ms} onChange={(v) => upSrc(i, (x) => { x.throttle_ms = Number(v) || 0; })} />
                        <NumberInput label={t("Dosya tamponu (MB)")} min={16} value={s.max_file_mb} onChange={(v) => upSrc(i, (x) => { x.max_file_mb = Number(v) || 512; })} />
                      </SimpleGrid>
                      <JsonInput label={t("Alan eşlemesi (ileri düzey)")} description={t("Profili ezmek için: {ex}", { ex: '{"user": ["fields.UserName"]}' })}
                        autosize minRows={2} formatOnBlur value={fieldsText[i] ?? "{}"}
                        onChange={(v) => setFieldsText((f) => ({ ...f, [i]: v }))} validationError={t("geçerli JSON değil")} />
                    </Stack>
                  </Accordion.Panel>
                </Accordion.Item>
              );
            })}
          </Accordion>
          {!isNew && <Text size="xs" c="dimmed">{t("Arşivi olan kaynaklar silinemez (iş geçmişi korunur).")}</Text>}
          <ErrorAlert error={save.error} />
          <Group justify="flex-end">
            <Button variant="default" onClick={onClose}>{t("Vazgeç")}</Button>
            <Button loading={save.isPending} onClick={() => save.mutate()}>{t("Kaydet")}</Button>
          </Group>
        </Stack>
      )}
    </Drawer>
  );
}

type Schedule = SourceConfig["schedule"];
const CONN_KEYS = ["enabled", "window_start", "window_end", "weekend_start", "weekend_end", "peak_start", "peak_end", "peak_slices"] as const;

/** Aynı ES'teki (bağlantıdaki) bütün kaynakların zamanlamasını tek yerden düzenler. */
function ConnectionSchedules({ cfg, up }: { cfg: TenantConfig; up: (fn: (c: TenantConfig) => void) => void }) {
  const urls = [...new Set(cfg.sources.map((s) => s.url).filter(Boolean))];
  if (!urls.length) return null;
  return (
    <Card withBorder padding="sm">
      <Stack gap="xs">
        <Text size="sm" fw={600}>{t("Bağlantı bazında zamanlama")}</Text>
        <Text size="xs" c="dimmed">
          {t("Buradaki değişiklik o ES'teki bütün kaynaklara yazılır. Tek bir kaynağa farklı değer gerekirse kaynağın kendi ayarından değiştirin. Mesai saatleri yalnız hafta içi geçerlidir; o saatlerde başlayan aktarım en fazla belirtilen dilimle okur.")}
        </Text>
        {urls.map((url) => <ConnectionSchedule key={url} cfg={cfg} url={url} up={up} />)}
      </Stack>
    </Card>
  );
}

function ConnectionSchedule({ cfg, url, up }: { cfg: TenantConfig; url: string; up: (fn: (c: TenantConfig) => void) => void }) {
  const srcs = cfg.sources.filter((s) => s.url === url);
  const first: Partial<Schedule> = srcs[0].schedule ?? {};
  const val = (s: SourceConfig, k: (typeof CONN_KEYS)[number]) => ((s.schedule ?? {}) as Partial<Schedule>)[k] ?? null;
  const mixed = CONN_KEYS.some((k) => srcs.some((s) => val(s, k) !== val(srcs[0], k)));
  const set = (patch: Partial<Schedule>) =>
    up((c) => c.sources.forEach((s) => { if (s.url === url) s.schedule = { ...s.schedule, ...patch }; }));
  return (
    <Card withBorder padding="xs">
      <Group justify="space-between" mb={4}>
        <Group gap="xs">
          <Text size="sm" fw={500}>{url}</Text>
          <Badge variant="light" size="sm">{t("{n} kaynak", { n: srcs.length })}</Badge>
          {mixed && <Badge color="orange" variant="light" size="sm">{t("kaynaklar arasında farklı")}</Badge>}
        </Group>
        <Switch label={t("Otomatik arşivleme")} checked={first.enabled ?? false}
          onChange={(e) => { const on = e.currentTarget.checked; set({ enabled: on }); }} />
      </Group>
      <SimpleGrid cols={{ base: 2, sm: 3 }} style={ALIGN_BOTTOM}>
        <TextInput size="xs" label={t("Başlangıç")} placeholder="01:00" value={first.window_start ?? ""}
          onChange={(e) => { const v = e.currentTarget.value; set({ window_start: v }); }} />
        <TextInput size="xs" label={t("Bitiş")} placeholder="06:00" value={first.window_end ?? ""}
          onChange={(e) => { const v = e.currentTarget.value; set({ window_end: v }); }} />
        <Group gap={4}>
          <Button size="xs" variant="light" onClick={() => set({ window_start: "01:00", window_end: "06:00" })}>{t("Gece")}</Button>
          <Button size="xs" variant="light" onClick={() => set({ window_start: "00:00", window_end: "23:59" })}>{t("Tüm gün")}</Button>
        </Group>
        <TextInput size="xs" label={t("Hafta sonu başlangıç")} placeholder={t("hafta içi ile aynı")} value={first.weekend_start ?? ""}
          onChange={(e) => { const v = e.currentTarget.value; set({ weekend_start: v || null }); }} />
        <TextInput size="xs" label={t("Hafta sonu bitiş")} placeholder="23:59" value={first.weekend_end ?? ""}
          onChange={(e) => { const v = e.currentTarget.value; set({ weekend_end: v || null }); }} />
        <Button size="xs" variant="light" onClick={() => set({ weekend_start: "00:00", weekend_end: "23:59" })}>{t("Hafta sonu tüm gün")}</Button>
        <TextInput size="xs" label={t("Mesai başlangıç")} placeholder={t("yok")} value={first.peak_start ?? ""}
          onChange={(e) => { const v = e.currentTarget.value; set({ peak_start: v || null }); }} />
        <TextInput size="xs" label={t("Mesai bitiş")} placeholder={t("yok")} value={first.peak_end ?? ""}
          onChange={(e) => { const v = e.currentTarget.value; set({ peak_end: v || null }); }} />
        <NumberInput size="xs" label={t("Mesaide en fazla dilim")} min={1} max={16} value={first.peak_slices ?? 1}
          onChange={(v) => set({ peak_slices: Math.max(1, Number(v) || 1) })} />
      </SimpleGrid>
    </Card>
  );
}

function EsSecretChange({ tenant, url, kind }: { tenant: string; url: string; kind: "password" | "api_key" }) {
  const qc = useQueryClient();
  const [value, setValue] = useState("");
  const save = useMutation({
    mutationFn: () => api.post(`/api/tenants/${tenant}/es-secret`, { url, kind, value }),
    onSuccess: () => {
      setValue("");
      notifications.show({ color: "teal", message: t("Şifre kaydedildi (bu ES'i kullanan bütün kaynaklar)") });
      qc.invalidateQueries({ queryKey: ["tenant", tenant] });
    },
  });
  return (
    <Group align="flex-end" gap="xs" style={{ gridColumn: "1 / -1" }}>
      <PasswordInput size="xs" w={260} autoComplete="new-password" value={value} onChange={(e) => setValue(e.currentTarget.value)}
        label={kind === "password" ? t("Şifreyi değiştir") : t("API anahtarını değiştir")} placeholder={t("yeni değer")} />
      <Button size="xs" variant="light" disabled={!value} loading={save.isPending} onClick={() => save.mutate()}>{t("Kaydet")}</Button>
      {save.error ? <Text size="xs" c="red">{(save.error as Error).message}</Text> : null}
    </Group>
  );
}
