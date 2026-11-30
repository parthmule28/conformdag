import openapiTS, { astToString, COMMENT_HEADER } from "openapi-typescript";
import { createConfig } from "@redocly/openapi-core";

const chunks = [];
for await (const chunk of process.stdin) {
  chunks.push(chunk);
}
const input = Buffer.concat(chunks).toString("utf8");
const document = JSON.parse(input);
const redocly = await createConfig(
  {
    rules: {
      "operation-operationId-unique": { severity: "error" },
      "operation-parameters-unique": { severity: "error" },
    },
  },
  { extends: ["minimal"] },
);
const ast = await openapiTS(document, {
  alphabetize: true,
  defaultNonNullable: false,
  emptyObjectsUnknown: true,
  enum: false,
  excludeDeprecated: false,
  redocly,
});
const generated = astToString(ast);
process.stdout.write(`${COMMENT_HEADER}${generated.endsWith("\n") ? generated : `${generated}\n`}`);
