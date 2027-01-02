import { SignIn } from "@clerk/nextjs";
import { AuthShell } from "@/components/auth/AuthShell";

export default function SignInPage() {
  return (
    <AuthShell>
      <SignIn
        appearance={{
          elements: {
            rootBox: "w-full max-w-sm",
            cardBox: "w-full shadow-none border-0 bg-transparent",
            card: "w-full shadow-none border-0 bg-transparent p-0",
            footer: "bg-transparent",
          },
        }}
      />
    </AuthShell>
  );
}
