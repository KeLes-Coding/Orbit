import Ajv2020 from "ajv/dist/2020";
import addFormats from "ajv-formats";
import schema from "./schema.json";
import type { Contracts } from "./types";

export type * from "./types";

const ajv = new Ajv2020({ ownProperties: true });
addFormats(ajv);
// Pydantic's discriminator mapping is metadata; oneOf and const enforce the tags.
ajv.addKeyword("discriminator");
ajv.addSchema(schema, "orbit");

export function isProtocol<K extends keyof Contracts>(
  name: K,
  value: unknown,
): value is Contracts[K] {
  const index = schema.oneOf.findIndex((root) => root.title === name);
  const validate = ajv.getSchema(`orbit#/oneOf/${index}`);
  if (!validate) throw new Error(`Unknown protocol contract: ${name}`);
  return validate(value) === true;
}
