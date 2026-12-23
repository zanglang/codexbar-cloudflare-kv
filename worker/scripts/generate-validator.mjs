import { mkdir, readFile, writeFile } from "node:fs/promises";
import Ajv2020 from "ajv/dist/2020.js";
import standaloneCode from "ajv/dist/standalone/index.js";
import addFormats from "ajv-formats";

const schema = JSON.parse(await readFile(new URL("../../usage-v1.schema.json", import.meta.url)));
// The schema declares parent types once and refines them inside conditional branches.
const ajv = new Ajv2020({ strict: true, strictTypes: false, ownProperties: true, code: { source: true } });
addFormats(ajv, ["date-time"]);
const output = new URL("../src/generated/", import.meta.url);
await mkdir(output, { recursive: true });
await writeFile(new URL("validate-snapshot.cjs", output), standaloneCode(ajv, ajv.compile(schema)));
