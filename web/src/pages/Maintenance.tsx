import { useState } from "react";
import {
  Alert, Badge, Button, Group, Modal, Paper, Progress, ScrollArea, SimpleGrid, Stack, Table, Text, TextInput, Title,
  Tooltip,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { IconRefresh, IconTrash } from "@tabler/icons-react";
import { api, qs, type MaintIndex, type MaintReport } from "../api";
import { ErrorAlert, TenantSourcePicker } from "../components";
import { bytes, dateShort, dateTime, num } from "../format";
import { t } from "../i18n";

const REASONS: Record<string, string> = {
  active: "aktif (yazılıyor)",
  retention: "saklama süresi dolmadı",
  not_archived: "arşivlenmemiş gün var",
  count_mismatch: "kayıt sayısı tutmuyor",
  not_locked: "kilitlenmemiş gün var",
  roundtrip_failed: "geri kurma sınavı kaldı",
};

export function MaintenancePage() {
  const qc = useQueryClient();
  const [tenant, setTenant] = useState<string | null>(null);
  const [source, setSource] = useState<string | null>(null);
  const [toDelete, setToDelete] = useState<MaintIndex | null>(null);
  const [confirm, setConfirm] = useState("");
  const ready = !!tenant && !!source;
  const key = ["maintenance", tenant, source];
  const q = useQuery({
    queryKey: key, enabled: ready,
    queryFn: () => api.get<MaintReport>("/api/maintenance" + qs({ tenant, source })),
  });
  const refresh = useMutation({
    mutationFn: () => api.post<{ recomputed: number }>("/api/maintenance/refresh", { tenant, source }),
    onSuccess: (r) => {
      notifications.show({ color: "teal", message: t("{n} indeks yeniden hesaplandı", { n: r.recomputed }) });
      qc.invalidateQueries({ queryKey: key });
    },
    onError: (e) => notifications.show({ color: "red", message: (e as Error).message }),
  });
  const del = useMutation({
    mutationFn: (index: string) => api.post<{ freed_bytes: number }>("/api/maintenance/delete", { tenant, source, index, confirm }),
    onSuccess: (r, index) => {
      notifications.show({ color: "teal", message: t("{i} silindi, {b} boşaldı", { i: index, b: bytes(r.freed_bytes) }) });
      setToDelete(null); setConfirm("");
      qc.invalidateQueries({ queryKey: key });
    },
  });
  const replicas = useMutation({
    mutationFn: () => api.post<{ indices: number }>("/api/maintenance/replicas", { tenant, source, replicas: 0 }),
    onSuccess: (r) => {
      notifications.show({ color: "teal", message: t("{n} indeksin kopya sayısı 0 yapıldı", { n: r.indices }) });
      qc.invalidateQueries({ queryKey: key });
    },
    onError: (e) => notifications.show({ color: "red", message: (e as Error).message }),
  });

  const d = q.data;
  const withReplicas = d?.indices.filter((i) => (i.replicas ?? 0) > 0).length ?? 0;

  return (
    <Stack>
      <Title order={3}>{t("ES bakımı")}</Title>
      <Text size="sm" c="dimmed">
        {t("Arşivlenip doğrulanan (WORM açıksa kilitlenen) günlerin ES indeksleri buradan silinir. Silme indeks bazındadır; disk anında boşalır, ES tarafında compact gerekmez.")}
      </Text>
      <Paper withBorder p="md">
        <Group align="flex-end" justify="space-between">
          <div style={{ flex: 1, maxWidth: 640 }}>
            <TenantSourcePicker tenant={tenant} source={source} required onChange={(a, b) => { setTenant(a); setSource(b); }} />
          </div>
          <Group>
            <Button variant="default" leftSection={<IconRefresh size={16} />} disabled={!ready} loading={refresh.isPending}
              onClick={() => refresh.mutate()}>{t("ES'ten yenile")}</Button>
          </Group>
        </Group>
      </Paper>
      <ErrorAlert error={q.error} />
      {d && (
        <>
          <SimpleGrid cols={{ base: 1, md: 3 }}>
            {d.disk.map((n) => (
              <Paper key={n.node} withBorder p="md">
                <Text size="xs" c="dimmed" tt="uppercase" fw={600}>{t("ES diski")} · {n.node}</Text>
                <Text size="xl" fw={700} c={n.percent >= d.disk_warn_percent ? "red" : undefined}>%{n.percent}</Text>
                <Progress value={n.percent} color={n.percent >= 90 ? "red" : n.percent >= d.disk_warn_percent ? "orange" : "indigo"} mt={4} />
                <Text size="xs" c="dimmed" mt={4}>{bytes(n.used)} / {bytes(n.total)}</Text>
              </Paper>
            ))}
            <Paper withBorder p="md">
              <Text size="xs" c="dimmed" tt="uppercase" fw={600}>{t("Silinebilir")}</Text>
              <Text size="xl" fw={700}>{bytes(d.deletable_bytes)}</Text>
              <Text size="xs" c="dimmed">{t("{n} indeks", { n: d.deletable_count })}</Text>
            </Paper>
            <Paper withBorder p="md">
              <Text size="xs" c="dimmed" tt="uppercase" fw={600}>{t("Otomatik silme")}</Text>
              <Text size="xl" fw={700}>{d.settings.auto_delete ? t("açık") : t("kapalı")}</Text>
              <Text size="xs" c="dimmed">
                {d.settings.auto_delete ? t("doğrulamadan {n} gün sonra", { n: d.settings.grace_days }) : t("Projeler ekranından açılır")}
              </Text>
            </Paper>
          </SimpleGrid>
          {d.disk.some((n) => n.percent >= d.disk_warn_percent) && (
            <Alert color="red" title={t("ES diski dolmak üzere")}>
              {t("ES %90'da shard taşımaya başlar, %95'te indeksleri salt okunur yapar ve log yazımı durur. Arşivlenen eski indeksleri silerek yer açın.")}
            </Alert>
          )}
          {withReplicas > 0 && d.disk.length === 1 && (
            <Alert color="blue" variant="light">
              <Group justify="space-between">
                <Text size="sm">{t("Tek düğümlü kümede {n} indeksin kopya sayısı 0'dan büyük; kopyalar atanamıyor (küme durumu sarı). Disk kullanımını değiştirmez.", { n: withReplicas })}</Text>
                <Button size="xs" variant="light" loading={replicas.isPending} onClick={() => replicas.mutate()}>{t("Kopya sayısını 0 yap")}</Button>
              </Group>
            </Alert>
          )}
          <Paper withBorder>
            <Group p="sm" justify="space-between">
              <Text fw={600}>{t("İndeksler")} <Text span c="dimmed" size="sm">({d.pattern})</Text></Text>
              <Text size="xs" c="dimmed">{t("ES'te kalma: {n} gün", { n: d.es_days })} · WORM: {d.lock}</Text>
            </Group>
            {d.indices.length === 0 ? (
              <Alert m="sm" color="gray">{t("Henüz indeks bilgisi yok; \"ES'ten yenile\" ile hesaplayın (ilk seferde birkaç dakika sürebilir).")}</Alert>
            ) : (
              <ScrollArea type="auto">
                <Table verticalSpacing={6} fz="sm" highlightOnHover>
                  <Table.Thead>
                    <Table.Tr>
                      <Table.Th>{t("İndeks")}</Table.Th><Table.Th>{t("Günler")}</Table.Th>
                      <Table.Th ta="right">{t("Kayıt")}</Table.Th><Table.Th ta="right">{t("Boyut")}</Table.Th>
                      <Table.Th>{t("Arşiv")}</Table.Th><Table.Th>{t("Durum")}</Table.Th><Table.Th />
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {d.indices.map((i) => (
                      <Table.Tr key={i.index}>
                        <Table.Td className="mono">{i.index}</Table.Td>
                        <Table.Td><Text size="xs">{i.first_day ? `${dateShort(i.first_day)} – ${dateShort(i.last_day)}` : "–"}</Text></Table.Td>
                        <Table.Td ta="right">{num(i.docs)}</Table.Td>
                        <Table.Td ta="right">{bytes(i.pri_bytes)}</Table.Td>
                        <Table.Td>
                          <Text size="xs">{t("{a}/{b} gün", { a: i.archived_days, b: i.days })}{d.lock !== "none" ? ` · ${t("kilitli {n}", { n: i.locked_days })}` : ""}</Text>
                          <Progress size="xs" value={i.days ? (i.archived_days / i.days) * 100 : 0} color={i.archived_days === i.days ? "teal" : "yellow"} />
                        </Table.Td>
                        <Table.Td>
                          {i.deletable ? (
                            <Tooltip disabled={!i.check} label={i.check ? t("Geri kurma sınavı geçti ({d}): {n} örnek", { d: dateShort(i.check.checked_at), n: i.check.sampled }) : ""}>
                              <Badge color="teal" variant="light">{t("silinebilir")}</Badge>
                            </Tooltip>
                          ) : (
                            <Group gap={4}>
                              {i.reasons.map((r) => (
                                <Tooltip key={r} disabled={r !== "not_archived" && r !== "roundtrip_failed"} multiline w={320}
                                  label={r === "roundtrip_failed" && i.check
                                    ? t("{m} / {n} örnek belge arşivden birebir geri kurulamadı. Farklı alanlar: {f}", {
                                      m: i.check.mismatch, n: i.check.sampled,
                                      f: [...new Set(i.check.examples.flatMap((e) => e.fields))].join(", ") || "-" })
                                    : t("Arşivlenmemiş günler: {d}", { d: i.not_archived.join(", ") + (i.not_archived_count > 10 ? " …" : "") })}>
                                  <Badge color={r === "active" ? "blue" : "gray"} variant="light">{t(REASONS[r])}</Badge>
                                </Tooltip>
                              ))}
                            </Group>
                          )}
                        </Table.Td>
                        <Table.Td>
                          <Button size="xs" color="red" variant="subtle" leftSection={<IconTrash size={14} />}
                            disabled={!i.deletable} onClick={() => { setToDelete(i); setConfirm(""); del.reset(); }}>{t("Sil")}</Button>
                        </Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              </ScrollArea>
            )}
          </Paper>
          {d.deletions.length > 0 && (
            <Paper withBorder p="md">
              <Text fw={600} mb="xs">{t("Silinen indeksler")}</Text>
              <Table fz="sm" verticalSpacing={4}>
                <Table.Tbody>
                  {d.deletions.map((x) => (
                    <Table.Tr key={x.id}>
                      <Table.Td className="mono">{x.index_name}</Table.Td>
                      <Table.Td>{x.first_day ? `${dateShort(x.first_day)} – ${dateShort(x.last_day)}` : ""}</Table.Td>
                      <Table.Td ta="right">{bytes(x.pri_bytes)}</Table.Td>
                      <Table.Td>{x.deleted_by}</Table.Td>
                      <Table.Td>{dateTime(x.deleted_at)}</Table.Td>
                    </Table.Tr>
                  ))}
                </Table.Tbody>
              </Table>
            </Paper>
          )}
        </>
      )}
      <Modal opened={toDelete !== null} onClose={() => setToDelete(null)} title={<Title order={4}>{t("İndeksi ES'ten sil")}</Title>}>
        {toDelete && (
          <Stack>
            <Text size="sm">
              <b className="mono">{toDelete.index}</b> · {num(toDelete.docs)} {t("kayıt")} · {bytes(toDelete.pri_bytes)}
            </Text>
            <Text size="sm" c="dimmed">
              {t("Bu indeksin verisi olan bütün günleri arşivde doğrulanmış durumda. Silme geri alınamaz; veriye bundan sonra yalnızca arşivden ulaşılır. Silmeden hemen önce ES'ten yeniden kontrol edilir.")}
            </Text>
            <TextInput label={t("Onaylamak için indeks adını yazın")} value={confirm} onChange={(e) => setConfirm(e.currentTarget.value)}
              placeholder={toDelete.index} autoComplete="off" />
            <ErrorAlert error={del.error} />
            <Group justify="flex-end">
              <Button variant="default" onClick={() => setToDelete(null)}>{t("Vazgeç")}</Button>
              <Button color="red" leftSection={<IconTrash size={16} />} disabled={confirm !== toDelete.index}
                loading={del.isPending} onClick={() => del.mutate(toDelete.index)}>{t("Sil")}</Button>
            </Group>
          </Stack>
        )}
      </Modal>
    </Stack>
  );
}
