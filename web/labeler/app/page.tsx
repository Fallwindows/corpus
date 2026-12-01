"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { useApp } from "@/components/AppProvider";

export default function Index() {
  const { workerId } = useApp();
  const router = useRouter();
  useEffect(() => { router.replace(workerId ? "/home" : "/signin"); }, [workerId, router]);
  return null;
}
