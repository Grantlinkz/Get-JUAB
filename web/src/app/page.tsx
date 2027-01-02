import { auth } from "@clerk/nextjs/server";
import { JobMatchesView } from "@/components/jobs/JobMatchesView";
import { LandingPage } from "@/components/landing/LandingPage";

export default async function HomePage() {
  if (process.env.NEXT_PUBLIC_AUTH_MODE === "single_tenant") {
    return <JobMatchesView />;
  }

  const { userId } = await auth();
  if (!userId) {
    return <LandingPage />;
  }

  return <JobMatchesView />;
}
