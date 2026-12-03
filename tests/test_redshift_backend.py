# -*- coding: utf-8 -*-

import unittest
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import django
import pytest
from django.conf import settings
from django.db import connections, models
from django.db.models import F, Value, sql
from django.db.models.functions import Extract, ExtractHour, ExtractSecond, Trunc, TruncDate, TruncHour, TruncTime
from django.db.utils import NotSupportedError
from django.core.management.color import no_style
from django.test import SimpleTestCase, override_settings

from conftest import postgres_fixture, skipif_no_database
from testapp.models import TestModel as SampleModel


def norm_sql(sql):
    return ' '.join(sql.split()).replace('( ', '(').replace(' )', ')').replace(' ;', ';')


class DatabaseWrapperTest(unittest.TestCase):

    def test_load_redshift_backend(self):
        db = connections['default']
        self.assertIsNotNone(db)


expected_ddl_normal = norm_sql(
    u'''CREATE TABLE "testapp_testmodel" (
    "id" integer identity(1, 1) NOT NULL PRIMARY KEY,
    "ctime" timestamp with time zone NOT NULL,
    "text" varchar(max) NOT NULL,
    "uuid" varchar(36) NOT NULL
)
;''')

expected_ddl_meta_keys = norm_sql(
    '''CREATE TABLE "testapp_testmodelwithmetakeys" (
    "id" {identity_type} identity(1, 1) NOT NULL PRIMARY KEY,
    "name" varchar(100) NOT NULL,
    "age" integer NOT NULL,
    "created_at" timestamp with time zone NOT NULL,
    "fk_id" integer NOT NULL
) DISTKEY("fk_id") SORTKEY("created_at", "id")
;''')


expected_dml_annotate = norm_sql(
    u'''SELECT
    "testapp_testparentmodel"."id",
    "testapp_testparentmodel"."age",
    COUNT("testapp_testchildmodel"."id") AS "cnt"
    FROM "testapp_testparentmodel"
    LEFT OUTER JOIN "testapp_testchildmodel"
    ON ("testapp_testparentmodel"."id" = "testapp_testchildmodel"."parent_id")
    GROUP BY
    "testapp_testparentmodel"."id",
    "testapp_testparentmodel"."age"
''')

expected_aggregate_filter_emulated = norm_sql(
    u'''SELECT
    "testapp_testparentmodel"."id",
    "testapp_testparentmodel"."age",
    COUNT(
        CASE WHEN "testapp_testparentmodel"."age" < %s
        THEN "testapp_testchildmodel"."id" ELSE NULL END
    ) AS "cnt"
    FROM "testapp_testparentmodel"
    LEFT OUTER JOIN "testapp_testchildmodel"
    ON ("testapp_testparentmodel"."id" = "testapp_testchildmodel"."parent_id")
    GROUP BY
    "testapp_testparentmodel"."id",
    "testapp_testparentmodel"."age"
''')

expected_dml_distinct = norm_sql(
    u'''SELECT DISTINCT
    "testapp_testmodel"."id",
    "testapp_testmodel"."ctime",
    "testapp_testmodel"."text",
    "testapp_testmodel"."uuid"
    FROM "testapp_testmodel"
''')


class ModelTest(unittest.TestCase):

    def check_model_creation(self, model, expected_ddl):
        conn = connections['default']
        statements, params = conn.creation.sql_create_model(model, no_style(), set())
        sql = norm_sql(''.join(statements))
        self.assertEqual(sql, expected_ddl)

    def test_annotate(self):
        from django.db.models import Count
        from testapp.models import TestParentModel
        query = TestParentModel.objects.annotate(cnt=Count('testchildmodel')).query
        compiler = query.get_compiler(using='default')
        sql = norm_sql(compiler.as_sql()[0])
        self.assertEqual(sql, expected_dml_annotate)

    def test_emulate_aggregate_filter(self):
        self.maxDiff = None
        from django.db.models import Count, Q
        from testapp.models import TestParentModel
        query = TestParentModel.objects.annotate(
            cnt=Count('testchildmodel', filter=Q(age__lt=10))
        ).query
        compiler = query.get_compiler(using='default')
        sql = norm_sql(compiler.as_sql()[0])
        self.assertEqual(sql, expected_aggregate_filter_emulated)

    def test_insert_uuid_field(self):
        import uuid
        from django.db.models import sql
        from testapp.models import TestModel
        obj = TestModel(uuid=uuid.uuid4())
        q = sql.InsertQuery(obj)
        q.insert_values(obj._meta.local_fields, [obj])
        statements = q.get_compiler('default').as_sql()
        # uuid is the last field of TestModel
        uuid_insert_value = statements[0][1][-1]
        # the Python value for insertion must be a string whose length is 32
        self.assertEqual(type(uuid_insert_value), str)
        self.assertEqual(len(uuid_insert_value), 32)

    def test_distinct(self):
        from testapp.models import TestModel
        query = TestModel.objects.distinct().query
        compiler = query.get_compiler(using='default')
        sql = norm_sql(compiler.as_sql()[0])
        self.assertEqual(sql, expected_dml_distinct)

    def test_binary_and_duration_field_preparation(self):
        delta = timedelta(seconds=90)
        fields = [PayloadModel._meta.get_field("raw"), PayloadModel._meta.get_field("elapsed")]
        q = sql.InsertQuery(PayloadModel)
        q.insert_values(fields, [PayloadModel(raw=b"\x01\x02", elapsed=delta)])
        [(insert_sql, params)] = q.get_compiler("default").as_sql()
        self.assertIn("%s, %s", insert_sql)
        self.assertEqual(bytes(params[0].adapted), b"\x01\x02")
        self.assertEqual(params[1], delta)

        q_expr = sql.InsertQuery(PayloadModel)
        q_expr.insert_values(fields, [PayloadModel(raw=Value(b"\x03"), elapsed=None)])
        [(expr_sql, expr_params)] = q_expr.get_compiler("default").as_sql()
        self.assertIn("%s", expr_sql)
        self.assertEqual(bytes(expr_params[0].adapted), b"\x03")
        self.assertIsNone(expr_params[1])

    @unittest.skipIf(django.VERSION < (6, 1), "Django 6.1 features")
    def test_bit_aggregations_not_supported(self):
        from django.db.models import BitAnd

        query = Event.objects.values("id").annotate(b=BitAnd("count")).query
        with self.assertRaises(NotSupportedError):
            query.get_compiler("default").as_sql()

    def test_distinct_with_fields(self):
        from testapp.models import TestModel
        query = TestModel.objects.distinct('text').query
        compiler = query.get_compiler(using='default')
        with self.assertRaises(NotSupportedError):
            compiler.as_sql()

    @override_settings(USE_TZ=True)
    def test_date_sql_accepts_only_valid_extract_tokens_and_binds_trunc_arguments(self):
        with pytest.raises(ValueError, match="Invalid lookup type"):
            SampleModel.objects.annotate(part=Extract("ctime", "invalid-token")).query.sql_with_params()

        tz = timezone(timedelta(0), "invalid-zone")
        query = SampleModel.objects.annotate(part=Trunc("ctime", "invalid-kind", tzinfo=tz)).values("part")
        sql, params = query.query.sql_with_params()
        assert "invalid-kind" not in sql and "invalid-zone" not in sql
        assert params == ("invalid-kind", "invalid-zone")


class UnsupportedFeatureRejectionTest(SimpleTestCase):
    def test_pattern_lookup_escapes_literal_value(self):
        assert SampleModel.objects.filter(text__icontains="a%b").query.sql_with_params()[1] == ("%a\\%b%",)

    @unittest.skipIf(django.VERSION < (6, 1), "Django 6.1 features")
    def test_unsupported_uuid_functions_decimal_precision_and_db_on_delete_are_rejected(self):
        from django.db.models.functions import UUID4, UUID7

        for function in (UUID4, UUID7):
            with self.subTest(function=function), pytest.raises(NotSupportedError):
                SampleModel.objects.annotate(u=function()).query.sql_with_params()

        class DbOnDeleteChild(models.Model):
            cascade = models.ForeignKey(SampleModel, models.DB_CASCADE, related_name="+")
            set_null = models.ForeignKey(SampleModel, models.DB_SET_NULL, null=True, related_name="+")
            set_default = models.ForeignKey(SampleModel, models.DB_SET_DEFAULT, db_default=1, related_name="+")
            amount = models.DecimalField()

            class Meta:
                app_label = "testapp"

        errors = {f.name: [e.id for e in f.check(databases=["default"])] for f in DbOnDeleteChild._meta.local_fields[1:]}
        assert errors == {
            "cascade": ["fields.E324"], "set_null": ["fields.E324"], "set_default": ["fields.E324"],
            "amount": ["fields.E130", "fields.E132"],
        }


class PayloadModel(models.Model):
    raw = models.BinaryField(null=True)
    elapsed = models.DurationField(null=True)

    class Meta:
        app_label = "testapp"
        managed = False


class Event(models.Model):
    occurred_at = models.DateTimeField()
    starts_at = models.TimeField(null=True)
    count = models.IntegerField()

    class Meta:
        app_label = "testapp"


@skipif_no_database
class ORMTest(unittest.TestCase):
    @postgres_fixture()
    def setUp(self):
        connection = connections["default"]
        with connection.schema_editor() as editor:
            editor.create_model(Event)
        self.addCleanup(self.drop_event_table, connection)
        self.instant = datetime(2024, 1, 1, 2, 30, tzinfo=timezone.utc)

    def drop_event_table(self, connection):
        with connection.schema_editor() as editor:
            editor.delete_model(Event)

    @override_settings(USE_TZ=True, TIME_ZONE="America/New_York")
    def test_date_and_datetime_queries_use_local_time(self):
        Event.objects.bulk_create([Event(occurred_at=self.instant, count=1)])
        local = ZoneInfo("America/New_York")
        assert list(Event.objects.dates("occurred_at", "day")) == [date(2023, 12, 31)]
        assert list(Event.objects.datetimes("occurred_at", "day")) == [datetime(2023, 12, 31, tzinfo=local)]
        assert Event.objects.values_list(
            ExtractHour("occurred_at"), TruncDate("occurred_at"), TruncTime("occurred_at"),
        ).get() == (21, date(2023, 12, 31), time(21, 30))

    @override_settings(USE_TZ=True)
    def test_time_field_operations(self):
        Event.objects.bulk_create([Event(occurred_at=self.instant, starts_at=time(12, 34, 56), count=1)])
        assert Event.objects.values_list(ExtractHour("starts_at"), flat=True).get() == 12
        for operation in (TruncHour, ExtractSecond):
            with self.subTest(operation=operation), pytest.raises(NotSupportedError):
                Event.objects.values_list(operation("starts_at"), flat=True).get()

    @override_settings(USE_TZ=True)
    def test_update_expression_on_save_and_queryset_writes(self):
        Event.objects.bulk_create([Event(occurred_at=self.instant, count=count) for count in (1, 5)])
        event, other = Event.objects.order_by("count")
        event.count = F("count") + 2
        event.save(update_fields=["count"])
        event.refresh_from_db()
        assert event.count == 3
        other.count = 7
        assert Event.objects.bulk_update([other], ["count"]) == 1
        assert Event.objects.update(count=F("count") + 1) == 2
        assert list(Event.objects.order_by("count").values_list("count", flat=True)) == [4, 8]


class MigrationTest(unittest.TestCase):

    def check_model_creation(self, model, expected_ddl):
        conn = connections['default']
        schema_editor = conn.schema_editor(collect_sql=True)
        schema_editor.deferred_sql = []
        schema_editor.create_model(model)
        sql = norm_sql(''.join(schema_editor.collected_sql))
        self.assertEqual(sql, expected_ddl)

    def test_create_model(self):
        from testapp.models import TestModel
        self.check_model_creation(TestModel, expected_ddl_normal)

    def test_create_table_meta_keys(self):
        from testapp.models import TestModelWithMetaKeys
        identity_type = "bigint" if settings.DEFAULT_AUTO_FIELD == "django.db.models.BigAutoField" else "integer"
        self.check_model_creation(TestModelWithMetaKeys, expected_ddl_meta_keys.format(identity_type=identity_type))

    @skipif_no_database
    def test_sqlmigrate(self):
        from django.db import connection
        from django.db.migrations.loader import MigrationLoader
        loader = MigrationLoader(connection)
        collect_sql = loader.collect_sql

        app_label, migration_name = 'testapp', '0001'
        migration = loader.get_migration_by_prefix(app_label, migration_name)
        target = (app_label, migration.name)

        plan = [(loader.graph.nodes[target], False)]
        sql_statements = collect_sql(plan)
        print('\n'.join(sql_statements))
        assert sql_statements  # It doesn't matter what SQL is generated.
