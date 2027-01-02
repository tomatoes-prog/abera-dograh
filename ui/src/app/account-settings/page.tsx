"use client";

import Link from "next/link";
import { Suspense, useEffect } from "react";

import { VerifyEmail } from "@/components/auth/VerifyEmail";
import { PageLayout, PageSection } from "@/components/layout/PageLayout";
import SpinLoader from "@/components/SpinLoader";
import { Button } from "@/components/ui/button";
import { useCopy } from "@/i18n/LocaleProvider";
import { useAuth } from "@/lib/auth";
import { accountProfile } from "@/lib/auth/profile";

import { PasswordForm } from "./PasswordForm";
import { StackSignInSettings } from "./StackSignInSettings";

export default function AccountSettingsPage() {
    const copy = useCopy();
    const { user, loading, redirectToLogin, logout } = useAuth();
    useEffect(() => {
        if (!loading && !user) redirectToLogin();
    }, [loading, user, redirectToLogin]);

    if (loading || !user) return <SpinLoader label={copy("Loading account…")} />;
    const { name, email } = accountProfile(user);
    const stackUser = "primaryEmail" in user ? user : null;

    return (
        <PageLayout title={copy("Account Settings")} width="narrow">
            <PageSection title={copy("Profile")} actions={
                <Button variant="outline" size="sm" onClick={() => void logout()}>{copy("Sign out")}</Button>
            }>
                <dl className="space-y-3 text-sm">
                    {name && name !== email && (
                        <div>
                            <dt className="text-muted-foreground">{copy("Name")}</dt>
                            <dd className="break-words">{name}</dd>
                        </div>
                    )}
                    <div>
                        <dt className="text-muted-foreground">{copy("Email")}</dt>
                        <dd className="break-all">{email || copy("No email address")}</dd>
                    </div>
                </dl>
                {stackUser && email && !stackUser.primaryEmailVerified && <VerifyEmail user={stackUser} />}
            </PageSection>

            {stackUser ? (
                <Suspense key={user.id} fallback={<SpinLoader inline label={copy("Loading sign-in settings…")} />}>
                    <StackSignInSettings user={stackUser} />
                </Suspense>
            ) : (
                <PageSection title={copy("Password")} key={user.id} description={copy("Changing your password signs you out on other devices.")}>
                    <PasswordForm email={email} hasPassword />
                </PageSection>
            )}

            <Link href="/workspace" className="inline-block text-sm font-medium underline-offset-4 hover:underline">
                {copy("Manage workspaces")}
            </Link>
        </PageLayout>
    );
}
