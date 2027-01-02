"use client";

import { UserButton, useUser } from "@clerk/nextjs";
import { Camera, Check, Monitor, Moon, Settings, Sun } from "lucide-react";
import { useTheme } from "next-themes";
import { useRef, useState } from "react";

export function AppUserButton() {
  const { user } = useUser();
  const { theme, setTheme } = useTheme();
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [uploadError, setUploadError] = useState<string | null>(null);

  const activeTheme = theme ?? "light";

  async function handleAvatarChange(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (!file || !user) return;
    setUploadError(null);
    try {
      await user.setProfileImage({ file });
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "Could not update profile picture");
    } finally {
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
    }
  }

  return (
    <div className="relative flex items-center">
      <input
        ref={fileInputRef}
        type="file"
        accept="image/*"
        className="sr-only"
        aria-label="Upload profile picture"
        onChange={(e) => void handleAvatarChange(e)}
      />
      <UserButton
        appearance={{
          elements: {
            avatarBox: "h-8 w-8 ring-1 ring-border transition hover:ring-accent",
          },
        }}
      >
        <UserButton.MenuItems>
          <UserButton.Link
            label="Settings"
            labelIcon={<Settings className="h-4 w-4" />}
            href="/settings"
          />
          <UserButton.Action
            label="Change profile picture"
            labelIcon={<Camera className="h-4 w-4" />}
            onClick={() => fileInputRef.current?.click()}
          />
          <UserButton.Action
            label={activeTheme === "light" ? "Light (Active)" : "Light"}
            labelIcon={
              activeTheme === "light" ? (
                <Check className="h-4 w-4 text-accent" />
              ) : (
                <Sun className="h-4 w-4" />
              )
            }
            onClick={() => setTheme("light")}
          />
          <UserButton.Action
            label={activeTheme === "dark" ? "Dark (Active)" : "Dark"}
            labelIcon={
              activeTheme === "dark" ? (
                <Check className="h-4 w-4 text-accent" />
              ) : (
                <Moon className="h-4 w-4" />
              )
            }
            onClick={() => setTheme("dark")}
          />
          <UserButton.Action
            label={activeTheme === "system" ? "System (Active)" : "System"}
            labelIcon={
              activeTheme === "system" ? (
                <Check className="h-4 w-4 text-accent" />
              ) : (
                <Monitor className="h-4 w-4" />
              )
            }
            onClick={() => setTheme("system")}
          />
          <UserButton.Action label="manageAccount" />
          <UserButton.Action label="signOut" />
        </UserButton.MenuItems>
      </UserButton>
      {uploadError && (
        <span
          role="alert"
          className="absolute right-0 top-10 z-50 w-56 rounded-lg border border-danger-border bg-danger-soft px-3 py-2 text-xs text-danger shadow-md"
        >
          {uploadError}
        </span>
      )}
    </div>
  );
}
