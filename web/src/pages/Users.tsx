import { useState } from "react";
import { Badge, Button, Group, Modal, Paper, PasswordInput, Select, Stack, Switch, Table, Text, TextInput, Title } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { IconKey, IconPlus } from "@tabler/icons-react";
import { api, type Role, type UserRow } from "../api";
import { useMe } from "../auth";
import { ErrorAlert } from "../components";
import { dateTime } from "../format";
import { t } from "../i18n";

const roleOptions = () => [{ value: "viewer", label: t("İzleyici (arama, durum)") }, { value: "admin", label: t("Yönetici (her şey)") }];

export function UsersPage() {
  const me = useMe();
  const qc = useQueryClient();
  const users = useQuery({ queryKey: ["users"], queryFn: () => api.get<UserRow[]>("/api/users") });
  const [adding, setAdding] = useState(false);
  const [pwFor, setPwFor] = useState<string | null>(null);

  const patch = useMutation({
    mutationFn: ({ username, ...body }: { username: string; role?: Role; active?: boolean }) =>
      api.patch(`/api/users/${encodeURIComponent(username)}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["users"] }),
    onError: (e) => notifications.show({ color: "red", message: (e as Error).message }),
  });

  return (
    <Stack>
      <Group justify="space-between">
        <Title order={3}>{t("Kullanıcılar")}</Title>
        <Button leftSection={<IconPlus size={16} />} onClick={() => setAdding(true)}>{t("Kullanıcı ekle")}</Button>
      </Group>
      <ErrorAlert error={users.error} />
      <Paper withBorder>
        <Table verticalSpacing="xs">
          <Table.Thead>
            <Table.Tr><Table.Th>{t("Kullanıcı")}</Table.Th><Table.Th>{t("Rol")}</Table.Th><Table.Th>{t("Aktif")}</Table.Th><Table.Th>{t("Son giriş")}</Table.Th><Table.Th>{t("Oluşturma")}</Table.Th><Table.Th /></Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {(users.data ?? []).map((u) => {
              const self = u.username === me.username;
              return (
                <Table.Tr key={u.username}>
                  <Table.Td>{u.username} {self && <Badge size="xs" variant="light">{t("siz")}</Badge>}</Table.Td>
                  <Table.Td w={240}>
                    <Select size="xs" data={roleOptions()} value={u.role} allowDeselect={false} disabled={self}
                      onChange={(v) => v && patch.mutate({ username: u.username, role: v as Role })} />
                  </Table.Td>
                  <Table.Td>
                    <Switch checked={u.active} disabled={self}
                      onChange={(e) => patch.mutate({ username: u.username, active: e.currentTarget.checked })} />
                  </Table.Td>
                  <Table.Td>{dateTime(u.last_login_at)}</Table.Td>
                  <Table.Td>{dateTime(u.created_at)}</Table.Td>
                  <Table.Td>
                    <Button size="xs" variant="subtle" leftSection={<IconKey size={14} />} onClick={() => setPwFor(u.username)}>{t("Şifre")}</Button>
                  </Table.Td>
                </Table.Tr>
              );
            })}
          </Table.Tbody>
        </Table>
      </Paper>
      <AddUser opened={adding} onClose={() => setAdding(false)} />
      <PasswordModal username={pwFor} onClose={() => setPwFor(null)} />
    </Stack>
  );
}

function AddUser({ opened, onClose }: { opened: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<Role>("viewer");
  const add = useMutation({
    mutationFn: () => api.post("/api/users", { username, password, role }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["users"] });
      notifications.show({ color: "teal", message: t("{u} eklendi", { u: username }) });
      setUsername(""); setPassword(""); setRole("viewer");
      onClose();
    },
  });
  return (
    <Modal opened={opened} onClose={onClose} title={<Title order={4}>{t("Kullanıcı ekle")}</Title>}>
      <form onSubmit={(e) => { e.preventDefault(); add.mutate(); }}>
        <Stack>
          <TextInput label={t("Kullanıcı adı")} description={t("küçük harf, rakam, . _ -")} value={username}
            onChange={(e) => setUsername(e.currentTarget.value.toLowerCase())} required autoComplete="off" />
          <PasswordInput label={t("Geçici şifre")} description={t("en az 10 karakter")} value={password}
            onChange={(e) => setPassword(e.currentTarget.value)} required autoComplete="new-password" />
          <Select label={t("Rol")} data={roleOptions()} value={role} onChange={(v) => setRole((v as Role) ?? "viewer")} allowDeselect={false} />
          <ErrorAlert error={add.error} />
          <Button type="submit" loading={add.isPending}>{t("Ekle")}</Button>
        </Stack>
      </form>
    </Modal>
  );
}

function PasswordModal({ username, onClose }: { username: string | null; onClose: () => void }) {
  const [password, setPassword] = useState("");
  const save = useMutation({
    mutationFn: () => api.patch(`/api/users/${encodeURIComponent(username!)}`, { password }),
    onSuccess: () => {
      notifications.show({ color: "teal", message: t("Şifre değiştirildi; kullanıcının açık oturumları kapatıldı") });
      setPassword("");
      onClose();
    },
  });
  return (
    <Modal opened={username !== null} onClose={onClose} title={<Title order={4}>{t("Şifre değiştir: {u}", { u: username })}</Title>}>
      <form onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <Stack>
          <PasswordInput label={t("Yeni şifre")} description={t("en az 10 karakter")} value={password}
            onChange={(e) => setPassword(e.currentTarget.value)} required autoComplete="new-password" />
          <Text size="xs" c="dimmed">{t("Kullanıcının tüm açık oturumları kapatılır.")}</Text>
          <ErrorAlert error={save.error} />
          <Button type="submit" loading={save.isPending}>{t("Kaydet")}</Button>
        </Stack>
      </form>
    </Modal>
  );
}
