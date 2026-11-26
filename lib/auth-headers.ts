import { createClient } from "@/lib/supabase/client";

/** JSON headers plus the signed-in user's Supabase JWT for the FastAPI backend. */
export async function authHeaders(): Promise<Record<string, string>> {
  const {
    data: { session },
  } = await createClient().auth.getSession();
  return {
    "Content-Type": "application/json",
    ...(session ? { Authorization: `Bearer ${session.access_token}` } : {}),
  };
}
