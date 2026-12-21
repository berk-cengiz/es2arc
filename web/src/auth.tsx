import { createContext, useContext, useEffect, type ReactNode } from "react";
import { type QueryClient, useQuery, useQueryClient } from "@tanstack/react-query";
import { Center, Loader } from "@mantine/core";
import { api, type Me } from "./api";
import { LoginPage } from "./pages/Login";

const AuthContext = createContext<Me | null>(null);

export function useMe(): Me {
  const me = useContext(AuthContext);
  if (!me) throw new Error("oturum yok");
  return me;
}

export const useIsAdmin = () => useMe().role === "admin";

/** Kullanıcı değişince önceki kullanıcının verisini at; "me" sorgusu (AuthGate onu izliyor) kalır. */
export function resetCache(qc: QueryClient) {
  qc.removeQueries({ predicate: (q) => q.queryKey[0] !== "me" });
}

export function AuthGate({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const me = useQuery({
    queryKey: ["me"],
    queryFn: () => api.get<Me>("/api/auth/me"),
    retry: false,
    staleTime: 60_000,
  });

  // Oturum süresi dolarsa herhangi bir istek 401 alır; giriş ekranına dönülür.
  useEffect(() => {
    const onUnauthorized = () => qc.setQueryData(["me"], null);
    window.addEventListener("es2arc:unauthorized", onUnauthorized);
    return () => window.removeEventListener("es2arc:unauthorized", onUnauthorized);
  }, [qc]);

  if (me.isLoading) {
    return (
      <Center h="100vh">
        <Loader />
      </Center>
    );
  }
  if (!me.data) {
    return <LoginPage onLogin={(user) => { resetCache(qc); qc.setQueryData(["me"], user); }} />;
  }
  return <AuthContext.Provider value={me.data}>{children}</AuthContext.Provider>;
}
