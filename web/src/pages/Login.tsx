import { useState } from "react";
import { Alert, Button, Center, Group, Paper, PasswordInput, SegmentedControl, Stack, Text, TextInput, Title } from "@mantine/core";
import { IconArchive } from "@tabler/icons-react";
import { api, type Me } from "../api";
import { t, useI18n, type Lang } from "../i18n";

export function LoginPage({ onLogin }: { onLogin: (me: Me) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const { lang, setLang } = useI18n();

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onLogin(await api.post<Me>("/api/auth/login", { username, password }));
    } catch (err) {
      setError((err as Error).message);
      setPassword("");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Center className="login-bg" p="md">
      <Paper withBorder p="xl" w={380} maw="100%" radius="lg">
        <form onSubmit={submit}>
          <Stack>
            <Stack gap={4} align="center">
              <div className="brand-mark" style={{ width: 44, height: 44, borderRadius: 10, marginBottom: 8 }}>
                <IconArchive size={26} stroke={1.8} />
              </div>
              <Title order={3}>es2arc</Title>
              <Text c="dimmed" size="sm">{t("Elasticsearch log arşivi · WORM korumalı")}</Text>
            </Stack>
            {error && <Alert color="red">{error}</Alert>}
            <TextInput label={t("Kullanıcı adı")} value={username} autoComplete="username" autoFocus
              onChange={(e) => setUsername(e.currentTarget.value)} required />
            <PasswordInput label={t("Şifre")} value={password} autoComplete="current-password"
              onChange={(e) => setPassword(e.currentTarget.value)} required />
            <Button type="submit" loading={busy} fullWidth>{t("Giriş")}</Button>
            <Group justify="center">
              <SegmentedControl size="xs" value={lang} onChange={(v) => setLang(v as Lang)}
                data={[{ value: "tr", label: "TR" }, { value: "en", label: "EN" }]} />
            </Group>
          </Stack>
        </form>
      </Paper>
    </Center>
  );
}
