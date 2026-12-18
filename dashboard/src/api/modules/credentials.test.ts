import { describe, expect, it } from "vitest";
import {
  DEFAULT_FIELDS_BY_KIND,
  defaultTestMethod,
  KIND_OPTIONS,
  RESERVED_FIELD_KEYS,
  missingAuthRoles,
  validateTemplateFields,
  type CredentialKind,
  type TemplateField,
} from "./credentials";

const KINDS: CredentialKind[] = [
  "http_basic",
  "api_key_header",
  "bearer_token",
  "oauth2",
  "client_credentials",
];

function clone(kind: CredentialKind): TemplateField[] {
  return DEFAULT_FIELDS_BY_KIND[kind].map((f) => ({ ...f }));
}

it.each(KINDS)("accepts a custom service URL key for %s", (kind) => {
  const fields = clone(kind);
  fields[0].key = "service_url";
  expect(validateTemplateFields(kind, fields)).toBeNull();
  fields[1].key = "base_url";
  expect(validateTemplateFields(kind, fields)).toContain("base_url");
});

it("does not count a service URL as a token", () => {
  const [address] = clone("bearer_token");
  address.key = "token";
  expect(missingAuthRoles("bearer_token", [address])).toEqual(["token"]);
});

it("prefers GET when allowed and never defaults to a disallowed method", () => {
  expect(defaultTestMethod(["POST", "GET"])).toBe("GET");
  expect(defaultTestMethod(["POST", "PATCH"])).toBe("POST");
  expect(defaultTestMethod([])).toBeUndefined();
});

describe("DEFAULT_FIELDS_BY_KIND", () => {
  it("covers all five kinds (frontend mirror of the backend sets)", () => {
    expect(KIND_OPTIONS.map((o) => o.value).sort()).toEqual([...KINDS].sort());
  });

  it("marks required field sets per kind", () => {
    expect(
      DEFAULT_FIELDS_BY_KIND.http_basic
        .filter((f) => f.required)
        .map((f) => f.key),
    ).toEqual(["base_url", "username", "password"]);
    expect(DEFAULT_FIELDS_BY_KIND.api_key_header.map((f) => f.key)).toEqual([
      "base_url",
      "api_key",
    ]);
    expect(DEFAULT_FIELDS_BY_KIND.bearer_token.map((f) => f.key)).toEqual([
      "base_url",
      "token",
    ]);
    expect(DEFAULT_FIELDS_BY_KIND.oauth2.map((f) => f.key).sort()).toEqual([
      "base_url",
      "client_id",
      "client_secret",
    ]);
    expect(
      DEFAULT_FIELDS_BY_KIND.client_credentials.map((f) => f.key).sort(),
    ).toEqual(["base_url", "client_id", "client_secret"]);
  });

  it("marks secret fields as password inputs", () => {
    for (const kind of KINDS) {
      for (const f of DEFAULT_FIELDS_BY_KIND[kind]) {
        if (f.secret) expect(f.input_type).toBe("password");
      }
    }
  });
});

describe("validateTemplateFields (dual validation, client half)", () => {
  it("accepts the defaults plus optional additions", () => {
    expect(
      validateTemplateFields("http_basic", clone("http_basic")),
    ).toBeNull();
    expect(
      validateTemplateFields("http_basic", [
        ...clone("http_basic"),
        {
          key: "region",
          label: { zh: "区域", en: "Region" },
          input_type: "text",
          required: false,
          secret: false,
        },
      ]),
    ).toBeNull();
  });

  it("reports missing authentication roles as warnings on a valid template", () => {
    const partial = clone("http_basic").slice(0, 2);
    expect(validateTemplateFields("http_basic", partial)).toBeNull();
    expect(missingAuthRoles("http_basic", partial)).toEqual(["password"]);
    expect(validateTemplateFields("bearer_token", [])).toBeNull();
    expect(missingAuthRoles("bearer_token", [])).toEqual(["token"]);
  });

  it("rejects reserved, duplicate and malformed keys", () => {
    const base = clone("bearer_token");
    for (const key of ["BadKey", "1x", "with space", ...RESERVED_FIELD_KEYS]) {
      expect(
        validateTemplateFields("bearer_token", [
          { ...base[0], key: base[0].key }, // keep token
          {
            key,
            label: { zh: "", en: "" },
            input_type: "text",
            required: false,
            secret: false,
          },
        ]),
      ).toBeTruthy();
    }
    expect(
      validateTemplateFields("bearer_token", [...base, { ...base[0] }]),
    ).toBeTruthy();
  });

  it("rejects secret fields rendered as plain text", () => {
    expect(
      validateTemplateFields("http_basic", [
        ...clone("http_basic").slice(0,2),
        { ...clone("http_basic")[2], input_type: "text" },
      ]),
    ).toBeTruthy();
  });

  it("caps the field count", () => {
    const extra = Array.from({ length: 11 }, (_, i) => ({
      key: `opt${i}`,
      label: { zh: "", en: "" },
      input_type: "text",
      required: false,
      secret: false,
    }));
    expect(
      validateTemplateFields("http_basic", [...clone("http_basic"), ...extra]),
    ).toBeTruthy();
  });
});
