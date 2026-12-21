import { useState } from "react";
import {
  ActionIcon, Alert, Badge, Button, Checkbox, Drawer, Group, Menu, Modal, NumberInput, Paper, Progress,
  ScrollArea, SegmentedControl, Select, Stack, Table, Tabs, Text, TextInput, Timeline, Title, Tooltip,
} from "@mantine/core";
import { DatePickerInput } from "@mantine/dates";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  IconCopy, IconDots, IconPlayerPause, IconPlayerPlay, IconPlayerStop, IconPlus, IconRefresh, IconTrash, IconX,
} from "@tabler/icons-react";
import dayjs from "dayjs";
import { useSearchParams } from "react-router-dom";
import { api, type QueueState, type Task, type TaskKind, type TaskPage, type TaskResult, type TenantConfig } from "../api";
import { useIsAdmin } from "../auth";
import { ErrorAlert, KeyValue, Pager, StatusBadge, TenantSourcePicker, usePaging } from "../components";
import { bytes, dateShort, dateTime, dayFormat, duration, isoDay, kindLabel, num } from "../format";
import { t as tr } from "../i18n";

const range = (t: Task) => (t.date_from === t.date_to ? dateShort(t.date_from) : `${dateShort(t.date_from)} – ${dateShort(t.date_to)}`);
const ACTIVE = ["queued", "running"];

type Action = "pause" | "resume" | "abort" | "cancel" | "retry" | "duplicate" | "delete";
const FINISHED = ["done", "failed", "cancelled"];

const KIND_SHORT: Record<string, string> = { export: "aktarım", recompact: "sıkıştırma", lock: "kilit", verify: "doğrulama" };

const PAUSE_REASONS: Record<string, string> = {
  user: "elle", global: "tümünü duraklat", error: "hata politikası", stale: "worker yanıt vermedi",
};

/** Çalışan iş için hız ve kalan süre tahmini. */
function estimate(t: Task) {
  const p = t.progress;
  if (t.status !== "running") return null;
  const rate = p.rate ?? null;
  const elapsed = p.day_started_at ? dayjs().diff(dayjs(p.day_started_at), "second") : null;
  const currentLeft = rate && p.of != null && p.done != null ? (p.of - p.done) / rate : null;
  const perDay = t.avg_day_seconds ?? (rate && p.of ? p.of / rate : elapsed);
  const daysLeft = Math.max(0, t.days_total - t.days_ok - t.days_failed - 1);
  const eta = currentLeft != null ? currentLeft + daysLeft * (perDay ?? 0) : perDay != null ? daysLeft * perDay : null;
  return { rate, eta, unit: t.kind === "export" ? tr("kayıt/sn") : tr("dosya/sn") };
}

export function TasksPage() {
  const isAdmin = useIsAdmin();
  const qc = useQueryClient();
  const [creating, setCreating] = useState(false);
  const [openId, setOpenId] = useState<number | null>(null);
  const [toDelete, setToDelete] = useState<Task | null>(null);
  const paging = usePaging("tasks");
  const [params] = useSearchParams();
  const initialGroup = params.get("group");
  const [group, setGroup] = useState<"all" | "active" | "failed" | "done">(
    initialGroup === "active" || initialGroup === "failed" || initialGroup === "done" ? initialGroup : "all");
  const tasks = useQuery({
    queryKey: ["tasks", group, paging.size, paging.offset],
    queryFn: () => api.get<TaskPage>(`/api/tasks?group=${group}&limit=${paging.size}&offset=${paging.offset}`),
    placeholderData: (prev) => prev,
    refetchInterval: (q) => ((q.state.data?.items ?? []).some((t) => ACTIVE.includes(t.status)) ? 3000 : 15000),
  });
  const items = tasks.data?.items ?? [];
  const counts = tasks.data?.counts;
  const queue = useQuery({ queryKey: ["queue"], queryFn: () => api.get<QueueState>("/api/queue"), refetchInterval: 10000 });

  const act = useMutation({
    mutationFn: ({ id, action }: { id: number; action: Action }) => action === "delete"
      ? api.del<{ status?: string; id?: number }>(`/api/tasks/${id}`)
      : api.post<{ status?: string; id?: number }>(`/api/tasks/${id}/${action}`),
    onSuccess: (r, v) => {
      qc.invalidateQueries({ queryKey: ["tasks"] });
      qc.invalidateQueries({ queryKey: ["task", v.id] });
      if (v.action === "duplicate") notifications.show({ color: "teal", message: tr("İş #{id} oluşturuldu", { id: r.id }) });
      if (v.action === "delete") { notifications.show({ color: "teal", message: tr("İş #{id} silindi", { id: v.id }) }); setToDelete(null); if (openId === v.id) setOpenId(null); }
    },
    onError: (e) => notifications.show({ color: "red", message: (e as Error).message }),
  });
  const globalPause = useMutation({
    mutationFn: (paused: boolean) => api.post("/api/queue/pause", { paused }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["queue"] }); qc.invalidateQueries({ queryKey: ["tasks"] }); },
    onError: (e) => notifications.show({ color: "red", message: (e as Error).message }),
  });

  const paused = queue.data?.global_pause.paused ?? false;
  const workers = queue.data?.workers ?? [];
  const aliveKinds = new Set(workers.filter((w) => w.alive).flatMap((w) => w.kinds));
  const waiting = items.filter((t) => t.status === "queued" && !aliveKinds.has(t.kind));

  return (
    <Stack>
      <Group justify="space-between">
        <Title order={3}>{tr("İşler")}</Title>
        <Group>
          {isAdmin && (paused ? (
            <Button color="teal" variant="light" leftSection={<IconPlayerPlay size={16} />} loading={globalPause.isPending}
              onClick={() => globalPause.mutate(false)}>{tr("Tümünü sürdür")}</Button>
          ) : (
            <Button color="orange" variant="light" leftSection={<IconPlayerPause size={16} />} loading={globalPause.isPending}
              onClick={() => globalPause.mutate(true)}>{tr("Tümünü duraklat")}</Button>
          ))}
          {isAdmin && <Button leftSection={<IconPlus size={16} />} onClick={() => setCreating(true)}>{tr("Yeni iş")}</Button>}
        </Group>
      </Group>

      <Group gap="xs">
        <Text size="sm" c="dimmed">{tr("Worker'lar:")}</Text>
        {workers.length === 0 && <Badge color="red" variant="light">{tr("hiç worker yok")}</Badge>}
        {workers.map((w) => (
          <Tooltip key={w.id} label={`${w.id} · ${tr("son sinyal")} ${dateTime(w.last_seen)} · ${w.current_task ? tr("iş #{id}", { id: w.current_task }) : tr("boşta")}`}>
            <Badge variant="dot" color={w.alive ? (w.current_task ? "blue" : "teal") : "gray"}>
              {w.kinds.map((k) => (KIND_SHORT[k] ? tr(KIND_SHORT[k]) : k)).join(", ")}{w.alive ? (w.current_task ? ` · #${w.current_task}` : ` · ${tr("boşta")}`) : ` · ${tr("yanıt yok")}`}
            </Badge>
          </Tooltip>
        ))}
      </Group>

      {paused && (
        <Alert color="orange" title={tr("Tüm işler duraklatıldı")}>
          {tr("Yeni iş başlamıyor ve zamanlayıcı iş eklemiyor; çalışan işler o anki günü bitirip duruyor.")}
          {queue.data?.global_pause.updated_by && ` (${queue.data.global_pause.updated_by}, ${dateTime(queue.data.global_pause.updated_at)})`}
        </Alert>
      )}
      {!paused && waiting.length > 0 && (
        <Alert color="yellow">
          {tr("Kuyrukta bekleyen {k} işi var ama bu türü çalıştıran canlı worker yok. Sunucuda worker süreçlerini kontrol edin.",
            { k: [...new Set(waiting.map((t) => kindLabel(t.kind)))].join(", ") })}
        </Alert>
      )}
      <ErrorAlert error={tasks.error} />

      <SegmentedControl size="xs" style={{ alignSelf: "flex-start" }} value={group}
        onChange={(v) => { setGroup(v as typeof group); paging.setPage(1); }}
        data={([["all", "Tümü"], ["active", "Etkin"], ["failed", "Hatalı"], ["done", "Biten"]] as const).map(([v, l]) => ({
          value: v, label: counts ? `${tr(l)} (${num(counts[v])})` : tr(l),
        }))} />

      <Paper withBorder>
        <ScrollArea type="auto">
          <Table highlightOnHover verticalSpacing="xs">
            <Table.Thead>
              <Table.Tr>
                <Table.Th>#</Table.Th><Table.Th>{tr("Tür")}</Table.Th><Table.Th>{tr("Proje / kaynak")}</Table.Th><Table.Th>{tr("Günler")}</Table.Th>
                <Table.Th>{tr("Durum")}</Table.Th><Table.Th w={300}>{tr("İlerleme")}</Table.Th><Table.Th>{tr("Başlatan")}</Table.Th><Table.Th>{tr("Oluşturma")}</Table.Th><Table.Th />
              </Table.Tr>
            </Table.Thead>
            <Table.Tbody>
              {items.map((t) => (
                <TaskRow key={t.id} t={t} isAdmin={isAdmin} onOpen={() => setOpenId(t.id)}
                  onAction={(action) => (action === "delete" ? setToDelete(t) : act.mutate({ id: t.id, action }))}
                  busy={act.isPending && act.variables?.id === t.id} />
              ))}
              {tasks.data && items.length === 0 && (
                <Table.Tr><Table.Td colSpan={9}><Text c="dimmed">{group === "all" ? tr("Henüz iş yok.") : tr("Bu süzgeçte iş yok.")}</Text></Table.Td></Table.Tr>
              )}
            </Table.Tbody>
          </Table>
        </ScrollArea>
        {tasks.data && tasks.data.total > 0 && <Pager paging={paging} total={tasks.data.total} />}
      </Paper>
      {isAdmin && <NewTaskModal opened={creating} onClose={() => setCreating(false)} />}
      <TaskDrawer id={openId} onClose={() => setOpenId(null)} />
      <Modal opened={toDelete !== null} onClose={() => setToDelete(null)} title={<Title order={4}>{tr("İş #{id} silinsin mi?", { id: toDelete?.id })}</Title>}>
        {toDelete && (
          <Stack>
            <Text size="sm">
              {kindLabel(toDelete.kind)} · {toDelete.tenant_id} / {toDelete.source_name} · {range(toDelete)}
            </Text>
            <Text size="sm" c="dimmed">
              {tr("Yalnızca iş kaydı ve günlüğü silinir. Arşivlenmiş veriye, manifest'lere ve kilitlere dokunulmaz; silme işlemi denetim kayıtlarına yazılır.")}
            </Text>
            <Group justify="flex-end">
              <Button variant="default" onClick={() => setToDelete(null)}>{tr("Vazgeç")}</Button>
              <Button color="red" leftSection={<IconTrash size={16} />} loading={act.isPending}
                onClick={() => act.mutate({ id: toDelete.id, action: "delete" })}>{tr("Sil")}</Button>
            </Group>
          </Stack>
        )}
      </Modal>
    </Stack>
  );
}

function TaskRow({ t, isAdmin, onOpen, onAction, busy }: {
  t: Task; isAdmin: boolean; onOpen: () => void; onAction: (a: Action) => void; busy: boolean;
}) {
  const est = estimate(t);
  const dayPct = t.status === "running" && t.progress.of ? ((t.progress.done ?? 0) / t.progress.of) * (100 / t.days_total) : 0;
  const pending = t.control === "abort" ? tr("hemen duruyor…") : t.control === "pause" || t.control === "pause_global" ? tr("gün bitince duracak")
    : t.control === "cancel" ? tr("gün bitince iptal") : null;
  const canPause = ["queued", "running"].includes(t.status) && !t.control;
  const canAbort = t.status === "running" && t.control !== "abort";
  const canResume = t.status === "paused" || (["failed", "cancelled"].includes(t.status) && t.days_ok + t.days_failed < t.days_total);
  const canRetry = ["failed", "done", "paused"].includes(t.status) && t.days_failed > 0;
  const canCancel = ["queued", "paused"].includes(t.status) || (t.status === "running" && t.control !== "cancel");

  return (
    <Table.Tr className="result-row" onClick={onOpen}>
      <Table.Td>{t.id}</Table.Td>
      <Table.Td>{kindLabel(t.kind)}</Table.Td>
      <Table.Td>{t.tenant_id} / {t.source_name}</Table.Td>
      <Table.Td>{range(t)}</Table.Td>
      <Table.Td>
        <Stack gap={2} align="flex-start">
          <StatusBadge status={t.status} />
          {t.status === "paused" && t.pause_reason && <Text size="xs" c="dimmed">{PAUSE_REASONS[t.pause_reason] ? tr(PAUSE_REASONS[t.pause_reason]) : t.pause_reason}</Text>}
          {pending && <Text size="xs" c="orange">{pending}</Text>}
        </Stack>
      </Table.Td>
      <Table.Td>
        <Progress.Root size={6}>
          <Progress.Section value={(t.days_ok / Math.max(1, t.days_total)) * 100} color="teal" />
          <Progress.Section value={(t.days_failed / Math.max(1, t.days_total)) * 100} color="red" />
          {dayPct > 0 && <Progress.Section value={dayPct} className="prog-current" />}
        </Progress.Root>
        <Text size="xs" c="dimmed" mt={2}>
          {tr("{a}/{b} gün", { a: t.days_ok, b: t.days_total })}{t.days_failed ? ` · ${tr("{n} hatalı", { n: t.days_failed })}` : ""}
          {t.status === "running" && t.progress.day ? ` · ${dateShort(t.progress.day)}: ${t.progress.message ?? ""}` : ""}
          {t.status === "running" && (t.progress.attempt ?? 1) > 1 ? ` (${tr("deneme {n}", { n: t.progress.attempt ?? 1 })})` : ""}
        </Text>
        {est && (est.rate || est.eta) ? (
          <Text size="xs" c="dimmed">
            {est.rate ? `${num(Math.round(est.rate))} ${est.unit}` : ""}{est.rate && est.eta ? " · " : ""}
            {est.eta ? tr("kalan ~{d}", { d: duration(est.eta) }) : ""}
          </Text>
        ) : null}
      </Table.Td>
      <Table.Td>{t.created_by}</Table.Td>
      <Table.Td><Text size="xs">{dateTime(t.created_at)}</Text></Table.Td>
      <Table.Td onClick={(e) => e.stopPropagation()}>
        {isAdmin && (
          <Group gap={4} wrap="nowrap">
            {canPause && (
              <Tooltip label={tr("Duraklat (gün bitince)")}><ActionIcon variant="subtle" color="yellow" loading={busy} onClick={() => onAction("pause")}><IconPlayerPause size={16} /></ActionIcon></Tooltip>
            )}
            {canResume && (
              <Tooltip label={tr("Devam et (kalan günler)")}><ActionIcon variant="subtle" color="teal" loading={busy} onClick={() => onAction("resume")}><IconPlayerPlay size={16} /></ActionIcon></Tooltip>
            )}
            <Menu withinPortal position="bottom-end">
              <Menu.Target><ActionIcon variant="subtle" color="gray"><IconDots size={16} /></ActionIcon></Menu.Target>
              <Menu.Dropdown>
                <Menu.Item leftSection={<IconPlayerStop size={14} />} color="orange" disabled={!canAbort} onClick={() => onAction("abort")}>
                  {tr("Hemen durdur (günü yarıda kes)")}
                </Menu.Item>
                <Menu.Item leftSection={<IconRefresh size={14} />} disabled={!canRetry} onClick={() => onAction("retry")}>
                  {tr("Hatalı günleri tekrar dene")}
                </Menu.Item>
                <Menu.Item leftSection={<IconCopy size={14} />} onClick={() => onAction("duplicate")}>{tr("Kopyala (aynı ayarlarla yeni iş)")}</Menu.Item>
                <Menu.Divider />
                <Menu.Item leftSection={<IconX size={14} />} color="red" disabled={!canCancel} onClick={() => onAction("cancel")}>{tr("İptal et")}</Menu.Item>
                <Tooltip label={tr("Önce iptal edin")} disabled={FINISHED.includes(t.status)} position="left">
                  <div>
                    <Menu.Item leftSection={<IconTrash size={14} />} color="red" disabled={!FINISHED.includes(t.status)}
                      onClick={() => onAction("delete")}>{tr("Sil")}</Menu.Item>
                  </div>
                </Tooltip>
              </Menu.Dropdown>
            </Menu>
          </Group>
        )}
      </Table.Td>
    </Table.Tr>
  );
}

function NewTaskModal({ opened, onClose }: { opened: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const yesterday = dayjs().subtract(1, "day").toDate();
  const [kind, setKind] = useState<TaskKind>("export");
  const [tenant, setTenant] = useState<string | null>(null);
  const [source, setSource] = useState<string | null>(null);
  const [days, setDays] = useState<[Date | null, Date | null]>([yesterday, yesterday]);
  const [force, setForce] = useState(false);
  const [deep, setDeep] = useState(false);
  const [workers, setWorkers] = useState<number | "">("");  // boş: kaynağın ayarı
  const [thenRecompact, setThenRecompact] = useState(true);
  const [onError, setOnError] = useState<"continue" | "pause">("continue");
  const [retries, setRetries] = useState<number>(2);
  const [target, setTarget] = useState<string>("");  // boş: kaynağın kendi ES'i
  const [prefix, setPrefix] = useState("");
  const tenantCfg = useQuery({
    queryKey: ["tenant", tenant], enabled: kind === "restore" && !!tenant,
    queryFn: () => api.get<TenantConfig>(`/api/tenants/${tenant}`),
  });
  const targets = tenantCfg.data?.sources.find((s) => s.name === source)?.restore_targets ?? [];

  const create = useMutation({
    mutationFn: () => api.post<{ id: number }>("/api/tasks", {
      kind, tenant, source, date_from: isoDay(days[0]!), date_to: isoDay(days[1] ?? days[0]!), force, deep, workers: workers === "" ? null : workers,
      then_recompact: thenRecompact, on_error: onError, retries,
      ...(kind === "restore" ? { target: target || null, index_prefix: prefix } : {}),
    }),
    onSuccess: (r) => {
      notifications.show({ color: "teal", message: tr("İş #{id} kuyruğa alındı", { id: r.id }) });
      qc.invalidateQueries({ queryKey: ["tasks"] });
      onClose();
    },
  });

  const n = days[0] ? dayjs(days[1] ?? days[0]).diff(dayjs(days[0]), "day") + 1 : 0;
  return (
    <Modal opened={opened} onClose={onClose} title={<Title order={4}>{tr("Yeni iş")}</Title>} size="lg">
      <Stack>
        <SegmentedControl value={kind} onChange={(v) => setKind(v as TaskKind)} fullWidth
          data={[{ value: "export", label: tr("Aktarım") }, { value: "recompact", label: tr("Yeniden sıkıştırma") }, { value: "verify", label: tr("Doğrulama") }, { value: "lock", label: tr("Kilitle") }, { value: "restore", label: tr("Geri yaz") }, { value: "index", label: tr("İndeksle") }]} />
        <Text size="sm" c="dimmed">
          {kind === "export" && tr("Seçilen günleri ES'ten okuyup arşive yazar (zstd 9) ve doğrular. Doğrulanmış günler atlanır.")}
          {kind === "recompact" && tr("Doğrulanmış günleri ES'e dokunmadan yüksek zstd seviyesi (kaynağın ayarı, varsayılan 19), güncel belge politikası ve sıralamayla yeniden yazar. Gün başına uzun sürebilir.")}
          {kind === "verify" && tr("Arşivdeki dosyaları manifest'e göre kontrol eder.")}
          {kind === "lock" && tr("Doğrulanmış günleri projenin saklama süresi boyunca WORM ile kilitler. Kilitli gün silinemez ve yeniden yazılamaz. (WORM açıksa recompact bunu zaten yapar.)")}
          {kind === "index" && tr("Doğrulanmış günler için arama indeksini kurar (IP, kullanıcı, iz no ve kelimeler hangi dosyada geçiyor). Dosyaları değişmemiş günler atlanır. Yeniden sıkıştırma sonunda kendiliğinden yapılır.")}
          {kind === "restore" && tr("Seçilen günlerin arşivdeki kayıtlarını aynı _id ile ES'e geri yazar. Hedefte aynı _id varsa dokunmaz (iki kez çalıştırmak güvenli). İndeks yoksa arşivdeki eşlemeyle kurulur; ILM ayarı kopyalanmaz.")}
        </Text>
        <TenantSourcePicker tenant={tenant} source={source} required onChange={(t, s) => { setTenant(t); setSource(s); }} />
        <DatePickerInput type="range" label={tr("Günler (UTC)")} value={days} onChange={setDays} maxDate={yesterday}
          valueFormat={dayFormat()} allowSingleDateInRange required />
        {(kind === "export" || kind === "recompact" || kind === "index") && (
          <Checkbox label={kind === "export" ? tr("Doğrulanmış günleri de yeniden yaz (--force)") : kind === "index" ? tr("Güncel olsa da yeniden kur") : tr("Ayarlar aynı olsa da yeniden yaz")}
            checked={force} onChange={(e) => setForce(e.currentTarget.checked)} />
        )}
        {kind === "export" && (
          <Checkbox label={tr("Ardından yeniden sıkıştır ve WORM açıksa kilitle")} checked={thenRecompact}
            onChange={(e) => setThenRecompact(e.currentTarget.checked)} />
        )}
        {kind === "restore" && (
          <Group grow align="flex-start">
            <Select label={tr("Hedef ES")} allowDeselect={false} value={target} onChange={(v) => setTarget(v ?? "")}
              data={[{ value: "", label: tr("Kaynağın kendi ES'i") }, ...targets.map((x) => ({ value: x.name, label: `${x.name} (${x.url})` }))]}
              description={targets.length ? undefined : tr("Başka hedefler Projeler ekranında kaynağa eklenir")} />
            <TextInput label={tr("İndeks ön eki")} placeholder="restored-" value={prefix}
              onChange={(e) => setPrefix(e.currentTarget.value.toLowerCase())}
              description={tr("Boş: özgün indeks adı. Örn. restored- → restored-<indeks>")} />
          </Group>
        )}
        {kind === "restore" && !target && !prefix && (
          <Alert color="yellow">{tr("Kaynağın kendi ES'ine özgün indeks adıyla yazılacak. İndeks ILM'e bağlıysa eski tarihli belgeler yeniden silinebilir; ön ek kullanmak daha güvenli.")}</Alert>
        )}
        {kind === "verify" && (
          <Checkbox label={tr("Derin doğrulama (dosyaları indirip SHA-256 kontrolü)")} checked={deep} onChange={(e) => setDeep(e.currentTarget.checked)} />
        )}
        {(kind === "recompact" || kind === "index" || (kind === "export" && thenRecompact)) && (
          <NumberInput label={tr("Paralel dosya (sıkıştırma)")} description={tr("Her biri ~1-2 GB bellek kullanır")} min={1} max={16}
            placeholder={tr("kaynak ayarı")} value={workers} onChange={(v) => setWorkers(v === "" ? "" : Number(v) || 1)} w={240} />
        )}
        <Paper withBorder p="sm">
          <Text size="sm" fw={600} mb={6}>{tr("Hata olursa")}</Text>
          <Group align="flex-end" grow>
            <NumberInput label={tr("Otomatik yeniden deneme")} description={tr("Her gün için; 1 dk, 2 dk… arayla")} min={0} max={5}
              value={retries} onChange={(v) => setRetries(Number(v) || 0)} />
            <Stack gap={4}>
              <Text size="sm" fw={500}>{tr("Denemeler de başarısızsa")}</Text>
              <SegmentedControl value={onError} onChange={(v) => setOnError(v as "continue" | "pause")}
                data={[{ value: "continue", label: tr("Kaydet, devam et") }, { value: "pause", label: tr("İşi duraklat") }]} />
            </Stack>
          </Group>
          <Text size="xs" c="dimmed" mt={6}>{tr("Hatalar iş günlüğüne yazılır; sonradan \"Hatalı günleri tekrar dene\" ile yalnız onlar çalıştırılır.")}</Text>
        </Paper>
        {kind === "export" && force && (
          <Alert color="yellow">{tr("Seçili günlerin mevcut arşivi silinip ES'ten yeniden yazılır (kilitli günler atlanır).")}</Alert>
        )}
        <ErrorAlert error={create.error} />
        <Group justify="space-between">
          <Text size="sm" c="dimmed">{tr("{n} gün", { n })}</Text>
          <Button leftSection={<IconPlayerPlay size={16} />} disabled={!tenant || !source || !days[0]}
            loading={create.isPending} onClick={() => create.mutate()}>{tr("Kuyruğa al")}</Button>
        </Group>
      </Stack>
    </Modal>
  );
}

function resultNote(r: TaskResult): string {
  return [
    r.error,
    r.duration_s != null ? duration(r.duration_s) : null,
    r.attempt && r.attempt > 1 ? tr("{n}. denemede", { n: r.attempt }) : null,
    r.blobs_noted ? tr("{n} belge nota çevrildi", { n: num(r.blobs_noted) }) : null,
    r.locked_until ? tr("kilit: {d}", { d: dateShort(r.locked_until) }) : null,
    r.slowdowns ? tr("ES yükü nedeniyle {n} kez yavaşlandı", { n: r.slowdowns }) : null,
    r.followup_task ? tr("sıkıştırma işi #{id}", { id: r.followup_task }) : null,
    r.created != null ? tr("{a} yazıldı, {b} zaten vardı", { a: num(r.created), b: num(r.existed ?? 0) }) : null,
    r.warnings?.length ? r.warnings.join("; ") : null,
  ].filter(Boolean).join(" · ");
}

const LOG_COLORS = { info: "blue", warn: "yellow", error: "red" } as const;

function TaskDrawer({ id, onClose }: { id: number | null; onClose: () => void }) {
  const q = useQuery({
    queryKey: ["task", id],
    enabled: id !== null,
    queryFn: () => api.get<Task>(`/api/tasks/${id}`),
    refetchInterval: (q) => (q.state.data && ACTIVE.includes(q.state.data.status) ? 3000 : false),
  });
  const t = q.data;
  const latest = new Map<string, TaskResult>();
  (t?.results ?? []).forEach((r) => latest.set(r.day, r));
  const est = t ? estimate(t) : null;
  const opts = t?.options ?? {};

  return (
    <Drawer opened={id !== null} onClose={onClose} position="right" size="xl" title={<Title order={4}>{tr("İş #{id}", { id })}</Title>}>
      <ErrorAlert error={q.error} />
      {t && (
        <Stack>
          <KeyValue rows={[
            [tr("Tür"), kindLabel(t.kind)], [tr("Proje / kaynak"), `${t.tenant_id} / ${t.source_name}`], [tr("Günler"), range(t)],
            [tr("Durum"), <Group gap={6}><StatusBadge status={t.status} />{t.pause_reason && t.status === "paused" && <Text size="xs" c="dimmed">{tr(PAUSE_REASONS[t.pause_reason] ?? t.pause_reason)}</Text>}</Group>],
            [tr("İlerleme"), tr("{a}/{b} gün tamam", { a: t.days_ok, b: t.days_total }) + (t.days_failed ? `, ${tr("{n} hatalı", { n: t.days_failed })}` : "")],
            ...(est ? [[tr("Hız / kalan"), `${est.rate ? `${num(Math.round(est.rate))} ${est.unit}` : "–"} · ${est.eta ? `~${duration(est.eta)}` : "–"}`] as [string, React.ReactNode]] : []),
            [tr("Hata politikası"), tr("{n} kez yeniden dene, sonra {then}", { n: opts.retries ?? 2, then: opts.on_error === "pause" ? tr("işi duraklat") : tr("kaydet ve devam et") })],
            [tr("Başlatan"), t.created_by], [tr("Başlangıç"), dateTime(t.started_at)], [tr("Bitiş"), dateTime(t.finished_at)],
            ["Worker", t.progress.worker ?? "–"],
            ...(t.error ? [[tr("Hata"), <Text c="red" size="sm">{t.error}</Text>] as [string, React.ReactNode]] : []),
          ]} />
          <Tabs defaultValue="days">
            <Tabs.List>
              <Tabs.Tab value="days">{tr("Günler")} ({latest.size})</Tabs.Tab>
              <Tabs.Tab value="log">{tr("Günlük")} ({t.log?.length ?? 0})</Tabs.Tab>
            </Tabs.List>
            <Tabs.Panel value="days" pt="sm">
              <Table fz="sm" verticalSpacing={4}>
                <Table.Thead><Table.Tr><Table.Th>{tr("Gün")}</Table.Th><Table.Th>{tr("Durum")}</Table.Th><Table.Th ta="right">{tr("Kayıt")}</Table.Th><Table.Th ta="right">{tr("Boyut")}</Table.Th><Table.Th>{tr("Not")}</Table.Th></Table.Tr></Table.Thead>
                <Table.Tbody>
                  {[...latest.values()].map((r) => (
                    <Table.Tr key={r.day}>
                      <Table.Td>{dateShort(r.day)}</Table.Td>
                      <Table.Td><StatusBadge status={r.skipped ? "skipped" : r.status} /></Table.Td>
                      <Table.Td ta="right">{r.rows != null ? num(r.rows) : "–"}</Table.Td>
                      <Table.Td ta="right">{r.bytes_before ? `${bytes(r.bytes_before)} → ${bytes(r.bytes)}` : bytes(r.bytes)}</Table.Td>
                      <Table.Td><Text size="xs" c={r.status === "failed" ? "red" : "dimmed"}>{resultNote(r)}</Text></Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
              {latest.size === 0 && <Text c="dimmed" size="sm">{tr("Henüz biten gün yok.")}</Text>}
            </Tabs.Panel>
            <Tabs.Panel value="log" pt="sm">
              <ScrollArea h={420} type="auto">
                <Timeline bulletSize={12} lineWidth={2}>
                  {[...(t.log ?? [])].reverse().map((e, i) => (
                    <Timeline.Item key={i} color={LOG_COLORS[e.level]}
                      title={<Text size="sm" c={e.level === "error" ? "red" : undefined}>{e.day ? `${dateShort(e.day)} · ` : ""}{e.message}</Text>}>
                      <Text size="xs" c="dimmed">{dateTime(e.at)}</Text>
                    </Timeline.Item>
                  ))}
                </Timeline>
              </ScrollArea>
            </Tabs.Panel>
          </Tabs>
        </Stack>
      )}
    </Drawer>
  );
}
