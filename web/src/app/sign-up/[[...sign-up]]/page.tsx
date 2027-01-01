import { SignUp } from "@clerk/nextjs";

export default function SignUpPage() {
  return (
    <div className="flex min-h-[75vh] items-center justify-center">
      <div className="rounded-xl border border-slate-800 bg-slate-900/60 p-6 shadow-xl">
        <SignUp
          appearance={{
            variables: {
              colorPrimary: "#10b981",
              colorBackground: "#0f172a",
              colorForeground: "#f1f5f9",
              colorInput: "#020617",
              colorInputForeground: "#f8fafc",
            },
          }}
        />
      </div>
    </div>
  );
}
