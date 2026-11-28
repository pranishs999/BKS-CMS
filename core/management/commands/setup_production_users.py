"""Management command to create production-ready users with proper role hierarchy.

Usage:
    python manage.py setup_production_users --superuser-email admin@bks.gov.np --superuser-password <password>
    python manage.py setup_production_users --interactive
"""

import sys
from django.core.management.base import BaseCommand, CommandError
from django.contrib.auth import get_user_model
from django.db import transaction

from core.models import AdminProfile

User = get_user_model()


class Command(BaseCommand):
    help = "Create production-ready users with proper 3-level role hierarchy."

    def add_arguments(self, parser):
        parser.add_argument(
            "--superuser-email",
            default="admin@bakaiya.gov.np",
            help="Email for the Super Admin user",
        )
        parser.add_argument(
            "--superuser-password",
            help="Password for Super Admin (required unless --interactive)",
        )
        parser.add_argument(
            "--superuser-username",
            default="superadmin",
            help="Username for Super Admin",
        )
        parser.add_argument(
            "--superuser-full-name",
            default="Bakaiya Krishi Saathi Super Admin",
            help="Full name for Super Admin",
        )
        parser.add_argument(
            "--staff-manager-email",
            default="staff.manager@bakaiya.gov.np",
            help="Email for Staff Manager",
        )
        parser.add_argument(
            "--staff-manager-password",
            help="Password for Staff Manager (required unless --interactive)",
        )
        parser.add_argument(
            "--staff-manager-username",
            default="staffmanager",
            help="Username for Staff Manager",
        )
        parser.add_argument(
            "--staff-manager-full-name",
            default="Senior Agriculture Officer",
            help="Full name for Staff Manager",
        )
        parser.add_argument(
            "--staff-email",
            default="staff@bakaiya.gov.np",
            help="Email for Staff user",
        )
        parser.add_argument(
            "--staff-password",
            help="Password for Staff user (required unless --interactive)",
        )
        parser.add_argument(
            "--staff-username",
            default="staffuser",
            help="Username for Staff user",
        )
        parser.add_argument(
            "--staff-full-name",
            default="Field Agriculture Officer",
            help="Full name for Staff user",
        )
        parser.add_argument(
            "--cleanup-test-users",
            action="store_true",
            help="Remove test users (qa_*, admin without profile) before creating production users",
        )
        parser.add_argument(
            "--interactive",
            action="store_true",
            help="Prompt for passwords interactively",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be created without saving",
        )

    def get_password(self, prompt: str, confirm: bool = True) -> str:
        """Get password from user input."""
        import getpass
        while True:
            pwd = getpass.getpass(prompt)
            if confirm:
                pwd2 = getpass.getpass("Confirm password: ")
                if pwd != pwd2:
                    self.stdout.write(self.style.ERROR("Passwords do not match. Try again."))
                    continue
            if len(pwd) < 10:
                self.stdout.write(self.style.ERROR("Password must be at least 10 characters."))
                continue
            return pwd

    def handle(self, *args, **options):
        interactive = options["interactive"]
        dry_run = options["dry_run"]
        cleanup = options["cleanup_test_users"]

        # Get or prompt for passwords
        superuser_password = options["superuser_password"]
        staff_manager_password = options["staff_manager_password"]
        staff_password = options["staff_password"]

        if interactive:
            self.stdout.write("Enter passwords for production users:")
            superuser_password = self.get_password("Super Admin password: ")
            staff_manager_password = self.get_password("Staff Manager password: ")
            staff_password = self.get_password("Staff password: ")
        else:
            if not superuser_password or not staff_manager_password or not staff_password:
                raise CommandError(
                    "All passwords required unless --interactive is used. "
                    "Use --interactive or provide --superuser-password, --staff-manager-password, --staff-password"
                )

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN - No changes will be saved"))

        with transaction.atomic():
            if cleanup:
                self.cleanup_test_users(dry_run)

            # Create Super Admin
            super_admin = self.create_super_admin(
                username=options["superuser_username"],
                email=options["superuser_email"],
                password=superuser_password,
                full_name=options["superuser_full_name"],
                dry_run=dry_run,
            )

            # Create Staff Manager
            staff_manager = self.create_staff_manager(
                username=options["staff_manager_username"],
                email=options["staff_manager_email"],
                password=staff_manager_password,
                full_name=options["staff_manager_full_name"],
                dry_run=dry_run,
            )

            # Create Staff
            staff = self.create_staff(
                username=options["staff_username"],
                email=options["staff_email"],
                password=staff_password,
                full_name=options["staff_full_name"],
                managed_by=staff_manager,
                dry_run=dry_run,
            )

        if not dry_run:
            self.stdout.write(self.style.SUCCESS("\n=== Production Users Created Successfully ==="))
            self.stdout.write(f"Super Admin:  {super_admin.username} ({super_admin.email})")
            self.stdout.write(f"Staff Manager: {staff_manager.username} ({staff_manager.email})")
            self.stdout.write(f"Staff:        {staff.username} ({staff.email})")
            self.stdout.write("\nRole Hierarchy:")
            self.stdout.write(f"  {super_admin.username} (Super Admin) manages all")
            self.stdout.write(f"    └─ {staff_manager.username} (Staff Manager) manages {staff.username}")
            self.stdout.write(f"        └─ {staff.username} (Staff)")
        else:
            self.stdout.write(self.style.SUCCESS("\nDRY RUN complete. No changes saved."))

    def cleanup_test_users(self, dry_run: bool):
        """Remove test users created by test suite."""
        test_usernames = ["qa_sa", "qa_ed", "qa_rev", "qa_admin", "qa_editor", "qa_reviewer", "admin"]
        if dry_run:
            self.stdout.write(f"Would delete test users: {', '.join(test_usernames)}")
            return

        deleted_count, _ = User.objects.filter(username__in=test_usernames).delete()
        if deleted_count:
            self.stdout.write(f"Deleted {deleted_count} test user(s)")

    def create_super_admin(self, username: str, email: str, password: str, full_name: str, dry_run: bool):
        """Create or update Super Admin user with profile."""
        if dry_run:
            self.stdout.write(f"Would create Super Admin: {username} ({email})")
            return None

        user, created = User.objects.get_or_create(
            username=username,
            defaults={
                "email": email,
                "is_superuser": True,
                "is_staff": True,
                "is_active": True,
            },
        )
        if created:
            user.set_password(password)
            user.save()
            self.stdout.write(f"Created Super Admin user: {username}")
        else:
            # Update existing user
            user.email = email
            user.is_superuser = True
            user.is_staff = True
            user.is_active = True
            user.set_password(password)
            user.save()
            self.stdout.write(f"Updated Super Admin user: {username}")

        # Create or update AdminProfile
        profile, created = AdminProfile.objects.get_or_create(
            user=user,
            defaults={
                "role": AdminProfile.ROLE_SUPER_ADMIN,
                "full_name": full_name,
                "email": email,
                "status": AdminProfile.STATUS_ACTIVE,
                "is_active_editor": True,
            },
        )
        if not created:
            profile.role = AdminProfile.ROLE_SUPER_ADMIN
            profile.full_name = full_name
            profile.email = email
            profile.status = AdminProfile.STATUS_ACTIVE
            profile.is_active_editor = True
            profile.save()
            self.stdout.write(f"Updated Super Admin profile: {username}")

        return user

    def create_staff_manager(self, username: str, email: str, password: str, full_name: str, dry_run: bool):
        """Create or update Staff Manager user with profile."""
        if dry_run:
            self.stdout.write(f"Would create Staff Manager: {username} ({email})")
            return None

        user, created = User.objects.get_or_create(
            username=username,
            defaults={
                "email": email,
                "is_superuser": False,
                "is_staff": False,
                "is_active": True,
            },
        )
        if created:
            user.set_password(password)
            user.save()
            self.stdout.write(f"Created Staff Manager user: {username}")
        else:
            user.email = email
            user.is_superuser = False
            user.is_staff = False
            user.is_active = True
            user.set_password(password)
            user.save()
            self.stdout.write(f"Updated Staff Manager user: {username}")

        profile, created = AdminProfile.objects.get_or_create(
            user=user,
            defaults={
                "role": AdminProfile.ROLE_STAFF_MANAGER,
                "full_name": full_name,
                "email": email,
                "status": AdminProfile.STATUS_ACTIVE,
                "is_active_editor": True,
            },
        )
        if not created:
            profile.role = AdminProfile.ROLE_STAFF_MANAGER
            profile.full_name = full_name
            profile.email = email
            profile.status = AdminProfile.STATUS_ACTIVE
            profile.is_active_editor = True
            profile.save()
            self.stdout.write(f"Updated Staff Manager profile: {username}")

        return user

    def create_staff(self, username: str, email: str, password: str, full_name: str, managed_by: User, dry_run: bool):
        """Create or update Staff user with profile."""
        if dry_run:
            self.stdout.write(f"Would create Staff: {username} ({email}) managed by {managed_by.username}")
            return None

        user, created = User.objects.get_or_create(
            username=username,
            defaults={
                "email": email,
                "is_superuser": False,
                "is_staff": False,
                "is_active": True,
            },
        )
        if created:
            user.set_password(password)
            user.save()
            self.stdout.write(f"Created Staff user: {username}")
        else:
            user.email = email
            user.is_superuser = False
            user.is_staff = False
            user.is_active = True
            user.set_password(password)
            user.save()
            self.stdout.write(f"Updated Staff user: {username}")

        profile, created = AdminProfile.objects.get_or_create(
            user=user,
            defaults={
                "role": AdminProfile.ROLE_STAFF,
                "full_name": full_name,
                "email": email,
                "status": AdminProfile.STATUS_ACTIVE,
                "is_active_editor": True,
                "managed_by": managed_by.cms_profile if managed_by else None,
            },
        )
        if not created:
            profile.role = AdminProfile.ROLE_STAFF
            profile.full_name = full_name
            profile.email = email
            profile.status = AdminProfile.STATUS_ACTIVE
            profile.is_active_editor = True
            profile.managed_by = managed_by.cms_profile if managed_by else None
            profile.save()
            self.stdout.write(f"Updated Staff profile: {username}")

        return user