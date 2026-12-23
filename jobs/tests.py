import json
import re
from datetime import datetime, timedelta
from datetime import timezone as datetime_timezone
from html import unescape
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from .adapters import normalize_remotive_job, parse_publication_date
from .html_utils import description_to_text
from .models import Job, Source
from .remotive_client import RemotiveAPIError, fetch_remotive_jobs
from .services import save_imported_job


class ImportRemotiveCommandTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "vacancy.json"
        fixture_path = Path(__file__).parent / "test_data" / "remotive_job.json"
        self.vacancy = json.loads(fixture_path.read_text(encoding="utf-8"))

    def run_command(self):
        output = StringIO()
        call_command("import_remotive", str(self.path), stdout=output)
        return output.getvalue()

    def test_requires_source(self):
        with self.assertRaisesMessage(CommandError, "no source chosen"):
            call_command("import_remotive", stdout=StringIO())
        self.assertEqual(Job.objects.count(), 0)
        self.assertEqual(Source.objects.count(), 0)

    def test_rejects_file_and_api_together(self):
        self.path.write_text(json.dumps(self.vacancy), encoding="utf-8")
        with self.assertRaisesMessage(
            CommandError, "Choose either a file path or --api, not both"
        ):
            call_command("import_remotive", str(self.path), "--api", stdout=StringIO())
        self.assertEqual(Job.objects.count(), 0)
        self.assertEqual(Source.objects.count(), 0)

    def test_api_mode_imports_jobs(self):
        output = StringIO()
        with patch(
            "jobs.management.commands.import_remotive.fetch_remotive_jobs",
            return_value=[self.vacancy],
        ) as mocked_fetch:
            call_command("import_remotive", "--api", stdout=output)

        mocked_fetch.assert_called_once_with()
        self.assertEqual(
            output.getvalue().splitlines(), ["API mode", "Created: 1, updated: 0"]
        )
        job = Job.objects.get()
        source = Source.objects.get()
        self.assertEqual(source.name, "Remotive")
        self.assertEqual(job.source, source)
        self.assertEqual(job.external_id, str(self.vacancy["id"]))
        self.assertEqual(job.title, self.vacancy["title"])

    def test_api_invalid_url_does_not_create_records(self):
        output = StringIO()
        invalid_vacancy = {**self.vacancy, "url": "ftp://example.com/jobs/456"}
        with patch(
            "jobs.management.commands.import_remotive.fetch_remotive_jobs",
            return_value=[invalid_vacancy],
        ) as mocked_fetch:
            with self.assertRaisesMessage(
                CommandError, "Vacancy 1: url must be a valid HTTP or HTTPS URL"
            ):
                call_command("import_remotive", "--api", stdout=output)

        mocked_fetch.assert_called_once_with()
        self.assertEqual(Job.objects.count(), 0)
        self.assertEqual(Source.objects.count(), 0)

    def test_import_creates_normalized_job_and_source(self):
        # Проверяет создание источника и вакансии с нормализованными полями через команду.
        self.vacancy["title"] = "  Python Developer  "
        self.vacancy["company_name"] = "  Example Company  "
        self.path.write_text(json.dumps(self.vacancy), encoding="utf-8")
        output = self.run_command()
        self.assertEqual(
            output.splitlines(),
            [
                f"Reading: {self.path}",
                "Created: 1, updated: 0",
            ],
        )
        job = Job.objects.get()
        source = Source.objects.get()
        self.assertEqual(source.name, "Remotive")
        self.assertEqual(source.website, "https://remotive.com/")
        self.assertEqual(job.source, source)
        self.assertEqual(job.external_id, "123")
        self.assertEqual(job.title, "Python Developer")
        self.assertEqual(job.company_name, "Example Company")
        self.assertEqual(job.original_url, self.vacancy["url"])
        self.assertEqual(job.description, "Build Django applications.\nWrite tests.")
        self.assertEqual(
            job.publication_date,
            datetime(2026, 9, 18, 16, 43, 22, tzinfo=datetime_timezone.utc),
        )

    def test_reimport_does_not_create_duplicates(self):
        # Проверяет, что повторный импорт сохраняет прежние записи вакансии и источника.
        self.path.write_text(json.dumps(self.vacancy), encoding="utf-8")
        self.run_command()
        original_job = Job.objects.get()
        original_source = Source.objects.get()

        output = self.run_command()

        self.assertEqual(Job.objects.get().pk, original_job.pk)
        self.assertEqual(Source.objects.get().pk, original_source.pk)
        self.assertIn("Created: 0, updated: 1", output.splitlines())

    def test_reimport_updates_existing_job(self):
        # Проверяет обновление названия и описания прежней вакансии без создания дубликата.
        self.path.write_text(json.dumps(self.vacancy), encoding="utf-8")
        self.run_command()
        job = Job.objects.get()
        source_id = job.source_id
        self.vacancy["title"] = "  Senior Python Developer  "
        self.vacancy["description"] = "<p>Build APIs.</p><p>Review code.</p>"
        self.path.write_text(json.dumps(self.vacancy), encoding="utf-8")

        output = self.run_command()

        job.refresh_from_db()
        self.assertEqual(Job.objects.get().pk, job.pk)
        self.assertEqual(Source.objects.get().pk, source_id)
        self.assertEqual(job.title, "Senior Python Developer")
        self.assertEqual(job.description, "Build APIs.\nReview code.")
        self.assertIn("Created: 0, updated: 1", output.splitlines())

    def test_import_reuses_source_by_unique_name(self):
        # Проверяет использование существующего источника Remotive с тем же именем.
        source = Source.objects.create(name="Remotive", website="https://remotive.com")
        self.path.write_text(json.dumps(self.vacancy), encoding="utf-8")

        self.run_command()

        self.assertEqual(Source.objects.get().pk, source.pk)
        self.assertEqual(Job.objects.get().source_id, source.pk)

    def test_import_and_reimport_list(self):
        # Проверяет импорт списка и обновление его вакансий с сохранением прежних ID записей.
        second = {**self.vacancy, "id": 456, "title": "Backend Developer"}
        self.path.write_text(json.dumps([self.vacancy, second]), encoding="utf-8")

        output = self.run_command()

        self.assertIn("Created: 2, updated: 0", output.splitlines())
        self.assertEqual(Source.objects.count(), 1)
        self.assertEqual(
            dict(Job.objects.values_list("external_id", "title")),
            {"123": "Python Developer", "456": "Backend Developer"},
        )
        original_ids = dict(Job.objects.values_list("external_id", "pk"))
        source_id = Source.objects.get().pk

        second["title"] = "Senior Backend Developer"
        self.path.write_text(json.dumps([self.vacancy, second]), encoding="utf-8")
        output = self.run_command()

        self.assertIn("Created: 0, updated: 2", output.splitlines())
        self.assertEqual(
            dict(Job.objects.values_list("external_id", "pk")), original_ids
        )
        self.assertEqual(Source.objects.get().pk, source_id)
        self.assertEqual(
            Job.objects.get(external_id="456").title, "Senior Backend Developer"
        )

    def test_list_counts_created_and_updated_separately(self):
        # Проверяет отдельный подсчёт созданных и обновлённых вакансий при импорте списка.
        self.path.write_text(json.dumps(self.vacancy), encoding="utf-8")
        self.run_command()
        second = {**self.vacancy, "id": 456}
        self.path.write_text(json.dumps([self.vacancy, second]), encoding="utf-8")

        output = self.run_command()

        self.assertIn("Created: 1, updated: 1", output.splitlines())
        self.assertEqual(Job.objects.count(), 2)
        self.assertEqual(Source.objects.count(), 1)

    def test_empty_list_does_not_create_source(self):
        # Проверяет нулевой результат импорта пустого списка без создания записей.
        self.path.write_text("[]", encoding="utf-8")

        output = self.run_command()

        self.assertIn("Created: 0, updated: 0", output.splitlines())
        self.assertEqual(Job.objects.count(), 0)
        self.assertEqual(Source.objects.count(), 0)

    def test_invalid_second_vacancy_prevents_all_writes(self):
        # Проверяет, что неправильная вторая вакансия предотвращает сохранение всего списка.
        for second, message in (
            (
                {**self.vacancy, "id": None, "url": "ftp://example.com/jobs/456"},
                "Vacancy 2: id is required",
            ),
            (
                {**self.vacancy, "url": "ftp://example.com/jobs/456"},
                "Vacancy 2: url must be a valid HTTP or HTTPS URL",
            ),
            (123, "Vacancy 2: expected a JSON object"),
        ):
            with self.subTest(second=second):
                self.path.write_text(
                    json.dumps([self.vacancy, second]), encoding="utf-8"
                )
                with self.assertRaisesMessage(CommandError, message):
                    self.run_command()
                self.assertEqual(Job.objects.count(), 0)
                self.assertEqual(Source.objects.count(), 0)

    def test_invalid_url_commansd_error(self):
        updated_vac = dict(self.vacancy)
        updated_vac["url"] = "test"
        self.path.write_text(json.dumps(updated_vac), encoding="utf-8")
        with self.assertRaisesMessage(
            CommandError, "Vacancy 1: url must be a valid HTTP or HTTPS URL"
        ):
            self.run_command()

    def test_invalid_list_does_not_update_existing_job(self):
        # Проверяет, что ошибка в списке оставляет существующую вакансию без изменений.
        self.path.write_text(json.dumps(self.vacancy), encoding="utf-8")
        self.run_command()
        job = Job.objects.get()
        changed = {**self.vacancy, "title": "Should not be saved"}
        self.path.write_text(json.dumps([changed, {}]), encoding="utf-8")

        with self.assertRaisesMessage(CommandError, "Vacancy 2: id is required"):
            self.run_command()

        job.refresh_from_db()
        self.assertEqual(job.title, self.vacancy["title"])
        self.assertEqual(Job.objects.count(), 1)
        self.assertEqual(Source.objects.count(), 1)

    def test_invalid_id_does_not_create_records(self):
        # Проверяет отклонение отсутствующего или пустого ID без создания вакансий и источников.
        invalid_fields = [
            {},
            {"id": None},
            {"id": ""},
            {"id": " "},
            {"id": "  "},
            {"id": "   "},
            {"id": "\t\n"},
        ]
        for fields in invalid_fields:
            with self.subTest(fields=fields):
                vacancy = self.vacancy.copy()
                del vacancy["id"]
                vacancy.update(fields)
                self.path.write_text(json.dumps(vacancy), encoding="utf-8")
                with self.assertRaisesMessage(CommandError, "id is required") as caught:
                    self.run_command()
                self.assertIsInstance(caught.exception.__cause__, ValueError)
                self.assertEqual(Job.objects.count(), 0)
                self.assertEqual(Source.objects.count(), 0)

    def test_missing_file(self):
        # Проверяет понятную ошибку команды при отсутствии файла.
        with self.assertRaisesMessage(CommandError, "File not found"):
            self.run_command()

    def test_invalid_json(self):
        # Проверяет ошибку команды при некорректном содержимом JSON.
        self.path.write_text("hello", encoding="utf-8")
        with self.assertRaisesMessage(CommandError, "Invalid JSON"):
            self.run_command()

    def test_non_object_json(self):
        # Проверяет отклонение JSON, который не является объектом или списком.
        for value in (None, 123, "text"):
            with self.subTest(value=value):
                self.path.write_text(json.dumps(value), encoding="utf-8")
                with self.assertRaisesMessage(CommandError, "Expected a JSON object"):
                    self.run_command()

    def test_invalid_title(self):
        # Проверяет отклонение отсутствующего, пустого или нестрокового названия вакансии.
        for value in (
            {},
            {"title": None},
            {"title": 123},
            {"title": ""},
            {"title": "   "},
        ):
            with self.subTest(value=value):
                vacancy = self.vacancy.copy()
                del vacancy["title"]
                vacancy.update(value)
                self.path.write_text(json.dumps(vacancy), encoding="utf-8")
                with self.assertRaisesMessage(CommandError, "title"):
                    self.run_command()

    def test_normalization_errors_preserve_message_and_cause(self):
        # Проверяет сохранение текста и причины ошибки нормализации без записи в базу.
        for field, value, message in (
            ("company_name", "   ", "company_name is required"),
            ("url", None, "url must be a string"),
            ("publication_date", None, "publication_date must be a string"),
        ):
            with self.subTest(field=field):
                vacancy = self.vacancy.copy()
                vacancy[field] = value
                self.path.write_text(json.dumps(vacancy), encoding="utf-8")
                with self.assertRaisesMessage(CommandError, message) as caught:
                    self.run_command()
                self.assertIsInstance(caught.exception.__cause__, ValueError)
                self.assertEqual(str(caught.exception), f"Vacancy 1: {message}")
                self.assertEqual(str(caught.exception.__cause__), message)
        self.assertEqual(Job.objects.count(), 0)
        self.assertEqual(Source.objects.count(), 0)

    def test_invalid_encoding(self):
        # Проверяет ошибку команды при чтении файла с недопустимыми байтами UTF-8.
        self.path.write_bytes(b"\xff")
        with self.assertRaisesMessage(CommandError, "UTF-8"):
            self.run_command()

    def test_directory_instead_of_file(self):
        # Проверяет ошибку чтения, если вместо файла указана папка.
        self.path.mkdir()
        with self.assertRaisesMessage(CommandError, "Cannot read file"):
            self.run_command()

    def test_api_503_error(self):
        original_error = RemotiveAPIError("503 error")

        with patch(
            "jobs.management.commands.import_remotive.fetch_remotive_jobs",
            side_effect=original_error,
        ) as mocked_urlopen:
            with self.assertRaisesMessage(
                CommandError,
                "503 error",
            ) as caught:
                call_command("import_remotive", "--api", stdout=StringIO())

        mocked_urlopen.assert_called_once()
        self.assertIs(caught.exception.__cause__, original_error)
        self.assertEqual(str(caught.exception), "Fetch error: 503 error")
        self.assertEqual(Job.objects.count(), 0)
        self.assertEqual(Source.objects.count(), 0)

    def test_api_error_preserves_existing_jobs(self):
        self.path.write_text(json.dumps(self.vacancy), encoding="utf-8")
        self.run_command()
        job = Job.objects.get()
        source = Source.objects.get()
        original_job = Job.objects.values().get(pk=job.pk)
        original_source = Source.objects.values().get(pk=source.pk)
        original_error = RemotiveAPIError("Remotive returned HTTP 503")

        with patch(
            "jobs.management.commands.import_remotive.fetch_remotive_jobs",
            side_effect=original_error,
        ) as mocked_fetch:
            with self.assertRaisesMessage(
                CommandError, "Fetch error: Remotive returned HTTP 503"
            ) as caught:
                call_command("import_remotive", "--api", stdout=StringIO())

        mocked_fetch.assert_called_once_with()
        self.assertIs(caught.exception.__cause__, original_error)
        self.assertEqual(Job.objects.count(), 1)
        self.assertEqual(Source.objects.count(), 1)
        job.refresh_from_db()
        self.assertEqual(job.title, original_job["title"])
        self.assertEqual(Job.objects.values().get(pk=job.pk), original_job)
        self.assertEqual(Source.objects.values().get(pk=source.pk), original_source)


class DescriptionToTextTests(SimpleTestCase):
    def test_list_items_are_separated_by_newline(self):
        # Проверяет разделение элементов HTML-списка переносами строк.
        self.assertEqual(
            description_to_text("<ul><li>Python</li><li>Django</li></ul>"),
            "Python\nDjango",
        )

    def test_script_content_is_ignored(self):
        # Проверяет удаление тегов script вместе с их содержимым из описания.
        self.assertEqual(
            description_to_text("<p>Hello</p><script>alert(1)</script><p>World</p>"),
            "Hello\nWorld",
        )

    def test_style_content_is_ignored(self):
        # Проверяет удаление тегов style вместе с их содержимым из описания.
        self.assertEqual(
            description_to_text("<style>p { color: red; }</style><p>Hello</p>"),
            "Hello",
        )

    def test_inline_tags_preserve_text_spacing(self):
        # Проверяет сохранение пробелов между словами после удаления строчных HTML-тегов.
        self.assertEqual(
            description_to_text("<p>Use <strong>Python</strong> daily.</p>"),
            "Use Python daily.",
        )

    def test_paragraphs_are_separated_by_newline(self):
        # Проверяет разделение HTML-абзацев переносами строк.
        self.assertEqual(
            description_to_text("<p>First</p><p>Second</p>"), "First\nSecond"
        )

    def test_br_becomes_newline(self):
        # Проверяет преобразование тега br в перенос строки.
        self.assertEqual(description_to_text("First<br>Second"), "First\nSecond")

    def test_html_entities_are_decoded(self):
        # Проверяет преобразование HTML-сущностей в обычные символы.
        self.assertEqual(
            description_to_text("<p>Python &amp; Django</p>"), "Python & Django"
        )

    def test_plain_text_is_preserved(self):
        # Проверяет сохранение обычного текста без HTML без изменений.
        self.assertEqual(description_to_text("Plain text"), "Plain text")

    def test_empty_string(self):
        # Проверяет, что обработка пустого описания возвращает пустую строку.
        self.assertEqual(description_to_text(""), "")


class JobSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        now = timezone.now()
        cls.older = Job.objects.create(
            title="Python Developer",
            company_name="ACME",
            original_url="https://example.com/jobs/1",
            publication_date=now - timedelta(days=1),
        )
        cls.newer = Job.objects.create(
            title="Python Engineer",
            company_name="acme Labs",
            original_url="https://example.com/jobs/2",
            publication_date=now,
        )
        cls.other = Job.objects.create(
            title="Java Developer",
            company_name="Example",
            original_url="https://example.com/jobs/3",
            publication_date=now,
        )

    def test_title_search_preserves_order_without_duplicates(self):
        # Проверяет поиск по названию без учёта регистра и крайних пробелов с сохранением порядка.
        for keyword in ("python", "PYTHON", "  python  "):
            with self.subTest(keyword=keyword):
                response = self.client.get(reverse("job_list"), {"q": keyword})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    list(response.context["jobs"]), [self.newer, self.older]
                )
                self.assertContains(response, f'value="{keyword.strip()}"')
                self.assertNotContains(response, "Java Developer")

    def test_search_by_company(self):
        # Проверяет поиск вакансий по названию компании без учёта регистра.
        response = self.client.get(reverse("job_list"), {"q": "acme"})
        self.assertEqual(list(response.context["jobs"]), [self.newer, self.older])
        self.assertContains(response, "Python Developer")

    def test_company_filter_exact_match(self):
        response = self.client.get(reverse("job_list"), {"company": " acme "})
        self.assertEqual(list(response.context["jobs"]), [self.older])
        self.assertContains(response, "ACME")

    def test_search_and_company_filter(self):
        tmp_vac = {
            "title": "Java Developer",
            "company_name": "ACME",
            "original_url": "https://example.com/jobs/2",
            "publication_date": timezone.now(),
        }
        Job.objects.create(**tmp_vac)
        response = self.client.get(
            reverse("job_list"), {"company": "acme", "q": "python"}
        )
        self.assertEqual(list(response.context["jobs"]), [self.older])
        self.assertContains(response, "ACME")

    def test_blank_company_filter(self):
        for params in (
            {"q": "python"},
            {"q": "python", "company": ""},
            {"q": "python", "company": "   "},
        ):
            with self.subTest(params=params):
                response = self.client.get(reverse("job_list"), params)
                self.assertEqual(
                    list(response.context["jobs"]), [self.newer, self.older]
                )

    def test_missing_or_blank_query_returns_all_jobs_across_pages(self):
        # Проверяет показ всех вакансий по страницам при отсутствующем или пустом запросе.
        for params in ({}, {"q": ""}, {"q": "   "}):
            with self.subTest(params=params):
                response = self.client.get(reverse("job_list"), params)
                self.assertEqual(
                    list(response.context["jobs"]),
                    [self.other, self.newer],
                )
                self.assertEqual(response.context["page_obj"].paginator.count, 3)
                second_page = self.client.get(
                    reverse("job_list"), {**params, "page": 2}
                )
                self.assertEqual(list(second_page.context["jobs"]), [self.older])

    def test_no_matches(self):
        # Проверяет пустой результат и сообщение, если поиск не нашёл вакансий.
        response = self.client.get(reverse("job_list"), {"q": "rust"})
        self.assertEqual(list(response.context["jobs"]), [])
        self.assertContains(response, "No jobs found")


class JobPaginationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        now = timezone.now()
        for number in range(1, 4):
            Job.objects.create(
                title=f"Python Developer {number}",
                company_name="ACME",
                original_url=f"https://example.com/jobs/{number}",
                publication_date=now + timedelta(minutes=number),
            )

    def test_same_date_pagination(self):
        Job.objects.update(publication_date=timezone.now())
        oldest_pk_job, middle_pk_job, newest_pk_job = Job.objects.order_by("pk")

        first = self.client.get(reverse("job_list"))
        second = self.client.get(reverse("job_list"), {"page": 2})

        self.assertEqual(list(first.context["jobs"]), [newest_pk_job, middle_pk_job])
        self.assertEqual(list(second.context["jobs"]), [oldest_pk_job])

    def test_first_page_contains_two_jobs(self):
        # Проверяет две вакансии на первой странице и общее количество найденных записей.
        response = self.client.get(reverse("job_list"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["jobs"]), 2)
        self.assertEqual(response.context["page_obj"].paginator.count, 3)
        self.assertContains(response, "Всего 3 вакансий")

    def test_second_page_contains_remaining_job_without_overlap(self):
        # Проверяет показ оставшейся вакансии на второй странице без повторов с первой.
        first = self.client.get(reverse("job_list"))
        second = self.client.get(reverse("job_list"), {"page": 2})
        self.assertEqual(second.status_code, 200)
        first_ids = {job.pk for job in first.context["jobs"]}
        second_ids = {job.pk for job in second.context["jobs"]}
        self.assertEqual(len(second_ids), 1)
        self.assertFalse(first_ids & second_ids)
        self.assertEqual(
            first_ids | second_ids, set(Job.objects.values_list("pk", flat=True))
        )
        self.assertEqual(second.context["jobs"][0].title, "Python Developer 1")

    def test_non_numeric_page_returns_first_page(self):
        # Проверяет показ первой страницы при нечисловом параметре page.
        response = self.client.get(reverse("job_list"), {"page": "abc"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].number, 1)
        self.assertEqual(len(response.context["jobs"]), 2)

    def test_company_is_preserved_in_page_links(self):
        Job.objects.update(company_name="Python & Co")

        Job.objects.create(
            title="Python Developer again",
            company_name="Not Python & Co",
            original_url="https://example.com/jobs/777",
            publication_date=timezone.now() + timedelta(minutes=1),
        )

        response = self.client.get(
            reverse("job_list"), {"q": "Python", "company": "Python & Co"}
        )
        self.assertEqual(response.context["page_obj"].paginator.count, 3)

        html = response.content.decode("utf-8")
        match = re.search(r'<a href="([^"]+)">\s*Next\s*</a>', html)
        self.assertIsNotNone(match)
        next_url = urljoin(response.wsgi_request.path, unescape(match.group(1)))
        second = self.client.get(next_url)

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.context["page_obj"].number, 2)
        self.assertEqual(second.context["keyword"], "Python")
        self.assertEqual(second.context["company"], "Python & Co")
        jobs = list(second.context["jobs"])
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company_name, "Python & Co")

    def test_too_big_pagination_number(self):
        response = self.client.get(reverse("job_list"), {"page": 999})
        oldest_job = Job.objects.earliest("publication_date")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["page_obj"].number,
            response.context["page_obj"].paginator.num_pages,
        )
        self.assertEqual(list(response.context["jobs"]), [oldest_job])

    def test_no_matches_returns_empty_page(self):
        # Проверяет корректную пустую страницу при отсутствии результатов поиска.
        response = self.client.get(reverse("job_list"), {"q": "nonexistent"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 0)
        self.assertContains(response, "No jobs found")

    def test_search_is_preserved_in_page_links(self):
        # Проверяет сохранение поискового запроса в ссылках перехода между страницами.
        first = self.client.get(reverse("job_list"), {"q": "Python Developer"})
        self.assertContains(first, "?q=Python%20Developer&amp;page=2")
        second = self.client.get(
            reverse("job_list"), {"q": "Python Developer", "page": 2}
        )
        self.assertContains(second, "?q=Python%20Developer&amp;page=1")


class JobDetailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        now = timezone.now()
        cls.job = Job.objects.create(
            title=f"Python Developer {1}",
            company_name="ACME",
            original_url=f"https://example.com/jobs/{1}",
            publication_date=now + timedelta(minutes=1),
        )

    def test_existing_job_returns_200(self):
        # Проверяет успешное открытие вакансии, используемые шаблоны и заголовки страницы.
        response = self.client.get(reverse("job_detail", args=[self.job.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "jobs/job_detail.html")
        self.assertTemplateUsed(response, "jobs/base.html")
        self.assertContains(response, f"<h1>{self.job.title}</h1>", html=True)
        self.assertContains(
            response, f"<title>{self.job.title} — Job Atlas</title>", html=True
        )

    def test_link_to_vac_is_proper(self):
        # Проверяет наличие ссылки на оригинальное объявление на странице вакансии.
        response = self.client.get(reverse("job_detail", args=[self.job.pk]))

        self.assertContains(
            response,
            f'href="{self.job.original_url}"',
        )

    def test_vac_do_not_exist(self):
        # Проверяет ответ 404 при запросе отсутствующей вакансии.
        missing_pk = self.job.pk + 1

        response = self.client.get(reverse("job_detail", args=[missing_pk]))

        self.assertEqual(response.status_code, 404)

    def test_description_escapes_html(self):
        # Проверяет экранирование HTML в описании при отображении страницы вакансии.
        self.job.description = "<script>alert('test')</script>"
        self.job.save()

        response = self.client.get(reverse("job_detail", args=[self.job.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, "<script>")

    def test_empty_description_shows_placeholder(self):
        # Проверяет сообщение об отсутствии описания на странице вакансии.
        response = self.client.get(reverse("job_detail", args=[self.job.pk]))

        self.assertContains(response, "No description available")

    def test_description_preserves_line_breaks(self):
        # Проверяет отображение переносов строк описания через HTML-теги br.
        self.job.description = "First line\nSecond line"
        self.job.save()

        response = self.client.get(reverse("job_detail", args=[self.job.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "First line<br>Second line")


class SouceTests(TestCase):
    def test_source_cannot_remove(self):
        # Проверяет запрет удаления источника, с которым связана вакансия.
        source = Source.objects.create(
            name="Test Source",
            website="https://example.com/",
        )

        Job.objects.create(
            title=f"Python Developer {1}",
            company_name="ACME",
            original_url=f"https://example.com/jobs/{1}",
            publication_date=timezone.now() + timedelta(minutes=1),
            source=source,
        )
        with self.assertRaises(ProtectedError):
            source.delete()

    def test_source_removes_if_not_used(self):
        # Проверяет удаление источника, у которого нет вакансий.
        source = Source.objects.create(
            name="Test Source",
            website="https://example.com/",
        )
        id = source.pk
        source.delete()
        self.assertFalse(Source.objects.filter(pk=id).exists())

    def test_source_len_of_vacs(self):
        # Проверяет набор вакансий каждого источника и связь вакансии с её источником.
        source = Source.objects.create(
            name="Test Source 1",
            website="https://example.com/",
        )
        source2 = Source.objects.create(
            name="Test Source 2",
            website="https://example2.com/",
        )
        job1 = Job.objects.create(
            title="Python Developer 1",
            company_name="ACME",
            original_url=f"https://example.com/jobs/{1}",
            publication_date=timezone.now() + timedelta(minutes=1),
            source=source,
        )
        job2 = Job.objects.create(
            title="Python Developer 2",
            company_name="ACME",
            original_url=f"https://example.com/jobs/{2}",
            publication_date=timezone.now() + timedelta(minutes=1),
            source=source2,
        )
        job3 = Job.objects.create(
            title="Python Developer 3",
            company_name="ACME",
            original_url="https://example.com/jobs/3",
            publication_date=timezone.now() + timedelta(minutes=1),
            source=source,
        )
        self.assertCountEqual(source.jobs.all(), [job1, job3])
        self.assertCountEqual(source2.jobs.all(), [job2])

        self.assertEqual(job1.source, source)
        self.assertEqual(job1.source_id, source.pk)


class ImportedJobTests(TestCase):
    def setUp(self):
        self.source = Source.objects.create(
            name="Test Source", website="https://example.com/"
        )
        self.data = {
            "title": "Python Developer",
            "company_name": "ACME",
            "original_url": "https://example.com/jobs/123",
            "publication_date": timezone.now(),
            "description": "Build Django applications",
        }

    def test_duplicate_external_id_for_same_source_is_rejected(self):
        # Проверяет запрет одинакового внешнего ID у двух вакансий одного источника.
        Job.objects.create(source=self.source, external_id="123", **self.data)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Job.objects.create(source=self.source, external_id="123", **self.data)
        self.assertEqual(Job.objects.count(), 1)

    def test_same_external_id_for_different_sources_is_allowed(self):
        # Проверяет возможность одинакового внешнего ID у вакансий разных источников.
        other_source = Source.objects.create(
            name="Other Source", website="https://other.example.com/"
        )
        first = Job.objects.create(source=self.source, external_id="123", **self.data)
        second = Job.objects.create(source=other_source, external_id="123", **self.data)
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(Job.objects.count(), 2)

    def test_repeated_import_updates_existing_job(self):
        # Проверяет обновление прежней вакансии функцией сохранения без создания дубликата.
        job, created = save_imported_job(self.source, "1", self.data)
        self.assertTrue(created)
        self.data["title"] = "Senior Python Developer"
        updated_job, created = save_imported_job(self.source, "1", self.data)
        self.assertFalse(created)
        self.assertEqual(job.pk, updated_job.pk)
        job.refresh_from_db()
        self.assertEqual(job.title, "Senior Python Developer")
        self.assertEqual(Job.objects.count(), 1)

    def test_missing_external_id_is_rejected_without_creating_jobs(self):
        # Проверяет отклонение пустого внешнего ID функцией сохранения без записи в базу.
        for external_id in (None, "", "   "):
            with self.subTest(external_id=external_id):
                with self.assertRaisesMessage(ValueError, "external_id is required"):
                    save_imported_job(self.source, external_id, self.data)
                self.assertEqual(Job.objects.count(), 0)

    def test_numeric_and_string_ids_update_same_job(self):
        # Проверяет, что числовой ID и его строковая запись определяют одну вакансию.
        job, created = save_imported_job(self.source, 123, self.data)
        self.assertTrue(created)
        self.data["title"] = "Updated title"
        updated_job, created = save_imported_job(self.source, "123", self.data)
        self.assertFalse(created)
        self.assertEqual(job.pk, updated_job.pk)
        job.refresh_from_db()
        self.assertEqual(job.external_id, "123")
        self.assertEqual(job.title, "Updated title")
        self.assertEqual(Job.objects.count(), 1)

    def test_zero_external_id_is_valid(self):
        # Проверяет сохранение вакансии с допустимым внешним ID, равным нулю.
        job, created = save_imported_job(self.source, 0, self.data)
        self.assertTrue(created)
        job.refresh_from_db()
        self.assertEqual(job.external_id, "0")
        self.assertEqual(Job.objects.count(), 1)

    def test_external_id_whitespace_is_trimmed(self):
        # Проверяет удаление крайних пробелов из внешнего ID при сохранении.
        job, created = save_imported_job(self.source, " 123 ", self.data)
        self.assertTrue(created)
        job.refresh_from_db()
        self.assertEqual(job.external_id, "123")


class RemotiveDataTests(SimpleTestCase):
    def setUp(self):
        path = Path(__file__).resolve().parent / "test_data" / "remotive_job.json"
        with open(path, "r", encoding="utf-8") as f:
            self.vacancy = json.load(f)

    def test_adapter_normalizes_id(self):
        # Проверяет преобразование ID в очищенную строку без изменения входного словаря.
        for value, expected in ((123, "123"), (0, "0"), (" \t123\n", "123")):
            with self.subTest(value=value):
                vacancy = self.vacancy.copy()
                vacancy["id"] = value
                before = vacancy.copy()
                external_id, _ = normalize_remotive_job(
                    vacancy, source_timezone=datetime_timezone.utc
                )
                self.assertEqual(external_id, expected)
                self.assertEqual(vacancy, before)

    def test_mock_vacancy(self):
        # Проверяет ожидаемые ID, название и HTML-описание в тестовом JSON-примере.
        job = self.vacancy
        self.assertEqual(job["id"], 123)
        self.assertEqual(job["title"], "Python Developer")
        self.assertIn("<p>", job["description"])

    def test_adapter_strips_spaces(self):
        # Проверяет удаление крайних пробелов из обязательных полей без изменения входных данных.
        raw_job = self.vacancy

        for field, result_field in (
            ("title", "title"),
            ("company_name", "company_name"),
            ("url", "original_url"),
        ):
            with self.subTest(field=field):
                padded_job = raw_job.copy()
                padded_job[field] = f"  {raw_job[field]}  "
                original = padded_job.copy()
                external_id, data = normalize_remotive_job(
                    padded_job, source_timezone=datetime_timezone.utc
                )
                self.assertEqual(data[result_field], raw_job[field])
                self.assertEqual(padded_job, original)

    def test_adapter_rejects_missing_required_fields(self):
        # Проверяет отказ при отсутствии обязательных полей без изменения исходного словаря.
        original_job = self.vacancy

        for field in ("title", "company_name", "url"):
            with self.subTest(field=field):
                raw_job = original_job.copy()
                del raw_job[field]
                before = raw_job.copy()
                with self.assertRaisesMessage(ValueError, field):
                    normalize_remotive_job(
                        raw_job, source_timezone=datetime_timezone.utc
                    )
                self.assertEqual(raw_job, before)

    def test_adapter_rejects_invalid_required_fields(self):
        # Проверяет отказ при неправильных обязательных полях без изменения исходных данных.
        original_job = self.vacancy

        for field in ("title", "company_name", "url"):
            for value in (None, 123, "", "   "):
                with self.subTest(field=field, value=value):
                    raw_job = original_job.copy()
                    raw_job[field] = value
                    before = raw_job.copy()
                    with self.assertRaisesMessage(ValueError, field):
                        normalize_remotive_job(
                            raw_job, source_timezone=datetime_timezone.utc
                        )
                    self.assertEqual(raw_job, before)

    def test_missing_description_becomes_empty_string(self):
        # Проверяет замену отсутствующего описания пустой строкой без изменения исходных данных.
        raw_job = self.vacancy.copy()
        del raw_job["description"]
        before = raw_job.copy()

        _, data = normalize_remotive_job(raw_job, source_timezone=datetime_timezone.utc)

        self.assertEqual(data["description"], "")
        self.assertEqual(raw_job, before)

    def test_none_description_becomes_empty_string(self):
        # Проверяет преобразование описания None в пустую строку без изменения исходных данных.
        raw_job = self.vacancy.copy()
        raw_job["description"] = None
        before = raw_job.copy()

        _, data = normalize_remotive_job(raw_job, source_timezone=datetime_timezone.utc)

        self.assertEqual(data["description"], "")
        self.assertEqual(raw_job, before)

    def test_description_is_converted_to_plain_text(self):
        # Проверяет очистку описания и преобразование HTML в текст без изменения исходных данных.
        for description, expected in (
            ("", ""),
            ("   ", ""),
            ("  First line\nSecond line  ", "First line\nSecond line"),
            (self.vacancy["description"], "Build Django applications.\nWrite tests."),
        ):
            with self.subTest(description=description):
                raw_job = self.vacancy.copy()
                raw_job["description"] = description
                before = raw_job.copy()

                _, data = normalize_remotive_job(
                    raw_job, source_timezone=datetime_timezone.utc
                )

                self.assertEqual(data["description"], expected)
                self.assertEqual(raw_job, before)

    def test_invalid_description_is_rejected(self):
        # Проверяет отклонение нестрокового описания без изменения исходной вакансии.
        for description in (123, [], {}):
            with self.subTest(description=description):
                raw_job = self.vacancy.copy()
                raw_job["description"] = description
                before = raw_job.copy()

                with self.assertRaisesMessage(ValueError, "description"):
                    normalize_remotive_job(
                        raw_job, source_timezone=datetime_timezone.utc
                    )

                self.assertEqual(raw_job, before)

    def test_adapter_works(self):
        # Проверяет нормализацию полей вакансии, даты и описания без изменения исходного словаря.
        raw_job = self.vacancy
        before = raw_job.copy()

        external_id, data = normalize_remotive_job(
            raw_job,
            source_timezone=datetime_timezone.utc,
        )
        self.assertEqual(external_id, "123")
        self.assertEqual(data["title"], "Python Developer")
        self.assertEqual(data["company_name"], raw_job["company_name"])
        self.assertEqual(data["original_url"], raw_job["url"])
        self.assertEqual(
            data["publication_date"],
            datetime(2026, 9, 18, 16, 43, 22, tzinfo=datetime_timezone.utc),
        )
        self.assertEqual(
            data["description"],
            "Build Django applications.\nWrite tests.",
        )
        self.assertNotIn("url", data)
        self.assertNotIn("id", data)
        self.assertNotIn("external_id", data)
        self.assertEqual(raw_job, before)

    def test_adapter_removes_script_content(self):
        # Проверяет удаление содержимого script нормализатором без изменения исходной вакансии.
        raw_job = self.vacancy.copy()
        raw_job["description"] = "<p>Hello</p><script>alert(1)</script>"
        before = raw_job.copy()

        _, data = normalize_remotive_job(raw_job, source_timezone=datetime_timezone.utc)

        self.assertEqual(data["description"], "Hello")
        self.assertEqual(raw_job, before)

    def test_adapter_rejects_date_without_timezone(self):
        # Проверяет отказ нормализатора при дате без часового пояса и без заданного пояса источника.
        raw_job = self.vacancy.copy()
        raw_job["date"] = "2026-09-18T16:43:22"
        with self.assertRaisesMessage(ValueError, "must include a timezone"):
            normalize_remotive_job(raw_job)

    def test_adapter_preserves_explicit_timezone(self):
        # Проверяет сохранение указанного в дате часового пояса при нормализации вакансии.
        raw_job = self.vacancy.copy()
        raw_job["publication_date"] = "2026-09-18T19:43:22+03:00"

        _, data = normalize_remotive_job(
            raw_job,
            source_timezone=datetime_timezone.utc,
        )

        result = data["publication_date"]

        self.assertIsInstance(result, datetime)
        self.assertEqual(result.utcoffset(), timedelta(hours=3))
        self.assertEqual((result.hour, result.minute, result.second), (19, 43, 22))

    def test_adapter_rejects_missing_publication_date(self):
        # Проверяет отказ нормализатора при отсутствии даты публикации.
        raw_job = self.vacancy.copy()
        del raw_job["publication_date"]
        with self.assertRaisesMessage(ValueError, "publication_date must be a string"):
            normalize_remotive_job(raw_job)

    def test_adapter_accepts_valid_url(self):
        copied_vac = dict(self.vacancy)
        for value in (
            "http://example.com/jobs/123",
            "  https://example.com/jobs/123  ",
        ):
            with self.subTest(value=value):
                copied_vac["url"] = value
                external_id, data = normalize_remotive_job(
                    copied_vac, source_timezone=datetime_timezone.utc
                )
                self.assertEqual(data["original_url"], value.strip())

    def test_adapter_rejects_invalid_url(self):
        copied_vac = dict(self.vacancy)
        for value in ("test", "ftp://example.com/jobs/123"):
            with self.subTest(value=value):
                copied_vac["url"] = value
                with self.assertRaisesMessage(
                    ValueError, "url must be a valid HTTP or HTTPS URL"
                ):
                    normalize_remotive_job(
                        copied_vac, source_timezone=datetime_timezone.utc
                    )

    def test_invalid_url_preserves_cause(self):
        copied_vac = dict(self.vacancy)
        copied_vac["url"] = "hello"
        with self.assertRaisesMessage(
            ValueError, "url must be a valid HTTP or HTTPS URL"
        ) as caught:
            normalize_remotive_job(copied_vac, source_timezone=datetime_timezone.utc)
        self.assertIsInstance(caught.exception.__cause__, ValidationError)

    def test_adapter_rejects_missing_or_blank_url(self):
        copied_vac = dict(self.vacancy)
        for value, result in (
            (None, "url must be a string"),
            ("", "url is required"),
            ("    ", "url is required"),
        ):
            with self.subTest(value=value, result=result):
                copied_vac["url"] = value
                with self.assertRaisesMessage(ValueError, result):
                    normalize_remotive_job(
                        copied_vac, source_timezone=datetime_timezone.utc
                    )

    def test_url_normalization_preserves_input(self):
        copied_vac = dict(self.vacancy)

        copied_vac["url"] = "  https://example.com/jobs/123  "
        external_id, data = normalize_remotive_job(
            copied_vac, source_timezone=datetime_timezone.utc
        )
        self.assertEqual(data["original_url"], "https://example.com/jobs/123")


class PublicationDateTests(SimpleTestCase):
    def test_date_with_utc_offset(self):
        # Проверяет преобразование строки даты с UTC-смещением в datetime с часовым поясом.
        result = parse_publication_date("2026-09-18T16:43:22+00:00")

        self.assertEqual(
            result,
            datetime(2026, 9, 18, 16, 43, 22, tzinfo=datetime_timezone.utc),
        )
        self.assertIsNotNone(result.utcoffset())

    def test_different_offsets_represent_same_instant(self):
        # Проверяет равенство дат с разными смещениями, обозначающих один момент времени.
        utc_date = parse_publication_date("2026-09-18T16:43:22+00:00")
        offset_date = parse_publication_date("2026-09-18T19:43:22+03:00")

        self.assertEqual(utc_date, offset_date)

    def test_date_without_timezone_is_rejected(self):
        # Проверяет отказ при дате без часового пояса, если пояс источника не задан.
        with self.assertRaisesMessage(ValueError, "must include a timezone"):
            parse_publication_date("2026-09-18T16:43:22")

    def test_invalid_values_are_rejected(self):
        # Проверяет отклонение пустых, нестроковых и некорректных значений даты.
        for value in (None, 123, "", "   ", "not-a-date"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    parse_publication_date(value)

    def test_naive_date_uses_explicit_source_timezone(self):
        # Проверяет назначение заданного пояса источника дате без собственного часового пояса.
        result = parse_publication_date(
            "2026-09-18T16:43:22", source_timezone=datetime_timezone.utc
        )
        expected = datetime(2026, 9, 18, 16, 43, 22, tzinfo=datetime_timezone.utc)

        self.assertEqual(result, expected)
        self.assertEqual(result.utcoffset(), timedelta(0))

    def test_existing_offset_is_not_overridden(self):
        # Проверяет, что пояс источника не заменяет уже указанное в дате смещение.
        result = parse_publication_date(
            "2026-09-18T19:43:22+03:00", source_timezone=datetime_timezone.utc
        )

        self.assertEqual(result.utcoffset(), timedelta(hours=3))
        self.assertEqual((result.hour, result.minute, result.second), (19, 43, 22))


class RemotiveImportTests(TestCase):
    def setUp(self):
        self.source = Source.objects.create(
            name="Test Source",
            website="https://example.com/",
        )

        path = Path(__file__).resolve().parent / "test_data" / "remotive_job.json"
        with open(path, encoding="utf-8") as file:
            self.raw_job = json.load(file)

    def test_wrong_id(self):
        # Проверяет отказ нормализатора при ID, равном None, пустой строке или пробелам.
        for value in [None, "", "   "]:
            with self.subTest(value=value):
                job = self.raw_job.copy()
                job["id"] = value

                with self.assertRaisesMessage(ValueError, "id is required"):
                    normalize_remotive_job(
                        job,
                        source_timezone=datetime_timezone.utc,
                    )

    def test_imports_job_from_json(self):
        # Проверяет создание вакансии из JSON через нормализацию и сохранение с нужным источником.
        external_id, data = normalize_remotive_job(
            self.raw_job,
            source_timezone=datetime_timezone.utc,
        )
        job, created = save_imported_job(
            self.source,
            external_id,
            data,
        )
        job.refresh_from_db()
        self.assertTrue(created)
        self.assertEqual(Job.objects.count(), 1)
        self.assertEqual(job.source, self.source)
        self.assertEqual(job.external_id, "123")

    def test_reimport_updates_existing_job(self):
        # Проверяет обновление названия и описания прежней вакансии без создания дубликата.
        external_id, data = normalize_remotive_job(
            self.raw_job,
            source_timezone=datetime_timezone.utc,
        )
        original_job, created = save_imported_job(self.source, external_id, data)
        self.assertTrue(created)

        updated_raw_job = self.raw_job.copy()
        updated_raw_job["title"] = "Senior Python Developer"
        updated_raw_job["description"] = "<p>Build APIs.</p><p>Review code.</p>"

        external_id, updated_data = normalize_remotive_job(
            updated_raw_job,
            source_timezone=datetime_timezone.utc,
        )
        saved_job, created_again = save_imported_job(
            self.source, external_id, updated_data
        )

        self.assertFalse(created_again)
        self.assertEqual(original_job.pk, saved_job.pk)

        original_job.refresh_from_db()

        self.assertEqual(original_job.title, "Senior Python Developer")
        self.assertEqual(original_job.description, "Build APIs.\nReview code.")
        self.assertEqual(Job.objects.count(), 1)


class RemotiveClientTests(SimpleTestCase):
    def test_returns_jobs(self):
        payload = {"jobs": [{"id": 123, "title": "Python Developer"}]}
        response = BytesIO(json.dumps(payload).encode("utf-8"))

        with patch(
            "jobs.remotive_client.urlopen",
            return_value=response,
        ) as mocked_urlopen:
            jobs = fetch_remotive_jobs()

        self.assertEqual(jobs, payload["jobs"])
        mocked_urlopen.assert_called_once()

        args, kwargs = mocked_urlopen.call_args
        request = args[0]
        self.assertEqual(
            request.full_url,
            "https://remotive.com/api/remote-jobs?category=software-dev",
        )
        self.assertEqual(kwargs["timeout"], 15)

    def test_connection_error(self):
        original_error = URLError("Connection refused")

        with patch(
            "jobs.remotive_client.urlopen",
            side_effect=original_error,
        ) as mocked_urlopen:
            with self.assertRaisesMessage(
                RemotiveAPIError,
                "Cannot connect to Remotive",
            ) as caught:
                fetch_remotive_jobs()

        mocked_urlopen.assert_called_once()
        self.assertIs(caught.exception.__cause__, original_error)

    def test_timeout_error(self):
        original_error = TimeoutError()

        with patch(
            "jobs.remotive_client.urlopen",
            side_effect=original_error,
        ) as mocked_urlopen:
            with self.assertRaisesMessage(
                RemotiveAPIError,
                "Remotive request timed out",
            ) as caught:
                fetch_remotive_jobs()

        mocked_urlopen.assert_called_once()
        self.assertIs(caught.exception.__cause__, original_error)

    def test_invalid_json(self):
        response = BytesIO(b"not valid json")

        with patch(
            "jobs.remotive_client.urlopen",
            return_value=response,
        ):
            with self.assertRaisesMessage(
                RemotiveAPIError,
                "Remotive returned invalid JSON",
            ) as caught:
                fetch_remotive_jobs()

        self.assertIsInstance(caught.exception.__cause__, json.JSONDecodeError)

    def test_503_error(self):
        original_error = HTTPError(
            url="https://example.com/api",
            code=503,
            msg="Service Unavailable",
            hdrs=None,
            fp=None,
        )

        with patch(
            "jobs.remotive_client.urlopen",
            side_effect=original_error,
        ) as mocked_urlopen:
            with self.assertRaisesMessage(
                RemotiveAPIError, "Remotive returned HTTP 503"
            ) as caught:
                fetch_remotive_jobs()

        mocked_urlopen.assert_called_once()
        self.assertEqual(str(caught.exception), "Remotive returned HTTP 503")
        self.assertIs(caught.exception.__cause__, original_error)

    def test_missing_jobs_field(self):
        response = BytesIO(json.dumps({}).encode("utf-8"))
        with patch(
            "jobs.remotive_client.urlopen",
            return_value=response,
        ) as mocked_urlopen:
            with self.assertRaisesMessage(
                RemotiveAPIError, "Expected a jobs list from Remotive"
            ) as caught:
                fetch_remotive_jobs()

        mocked_urlopen.assert_called_once()

        self.assertEqual(str(caught.exception), "Expected a jobs list from Remotive")

    def test_invalid_response_structure(self):
        for payload, expected_message in [
            ([], "Expected a JSON object from Remotive"),
            ({"jobs": {}}, "Expected a jobs list from Remotive"),
            ({"jobs": "string"}, "Expected a jobs list from Remotive"),
            ({"jobs": None}, "Expected a jobs list from Remotive"),
        ]:
            with self.subTest(payload=payload):
                response = BytesIO(json.dumps(payload).encode("utf-8"))
                with patch(
                    "jobs.remotive_client.urlopen",
                    return_value=response,
                ) as mocked_urlopen:
                    with self.assertRaisesMessage(
                        RemotiveAPIError, expected_message
                    ) as caught:
                        fetch_remotive_jobs()

                mocked_urlopen.assert_called_once()
                self.assertEqual(str(caught.exception), expected_message)

    def test_empty_jobs_list(self):
        response = BytesIO(b'{"jobs": []}')
        with patch(
            "jobs.remotive_client.urlopen",
            return_value=response,
        ) as mocked_urlopen:
            jobs = fetch_remotive_jobs()

        mocked_urlopen.assert_called_once()
        self.assertEqual(jobs, [])
