# Deploying staging (AWS)

One CloudFormation stack, [aws/staging.yaml](../aws/staging.yaml): a private encrypted bucket, one Lambda function
(a lock object in the bucket keeps one writer of the database at a time) behind an HTTP API, Textract, Secrets Manager, alarms by email and a monthly budget alert.
Cost at demo use is expected to stay within a few US dollars a month (Lambda, Textract pages, S3).

The account owner does the steps that need the AWS console and Firebase console; nothing here needs AWS access keys.

1. **Build the package** (any computer): `cd frontend && npm run build && cd .. && python aws/build_staging.py`
   → `dist/lambda.zip` and its SHA-256. (Or download it from the GitHub release.)
2. **Upload the package**: AWS console → S3 → a code bucket (e.g. the one used for other demos) → upload
   `lambda.zip` as `docintel/lambda.zip`. Or in CloudShell: `aws s3 cp lambda.zip s3://<code-bucket>/docintel/lambda.zip`.
3. **Create the stack** in CloudShell (region ap-southeast-1):
   ```
   aws cloudformation deploy --stack-name docintel-staging --template-file staging.yaml \
     --capabilities CAPABILITY_IAM --parameter-overrides CodeBucket=<code-bucket> \
     FirebaseProjectId=<project> FirebaseApiKey=<web api key> AlertEmail=<you> \
     "Invites=<you>=org-a:compliance_manager; <second account>=org-a:reviewer; <third>=org-a:uploader"
   ```
   One email has one role per organisation, so the full upload → review flow needs two or three Google accounts.
4. **Confirm** the two emails from AWS (alarms and budget).
5. **Firebase**: Authentication → Settings → Authorized domains → add the stack output `Url` host.
6. **Check**: open the URL, sign in, upload `samples/invoices/INV09_kedai.jpg` (a scan, so Textract runs), wait for
   *needs review* / *ready*, open the viewer, approve, search, open Analytics.

Update: build, upload with a new key (e.g. `docintel/lambda-<commit>.zip`), then
`aws cloudformation deploy ... --parameter-overrides CodeKey=docintel/lambda-<commit>.zip` (other parameters kept with
`--parameter-overrides` only for what changes). Roll back the same way with the previous key.

Remove: empty the documents bucket (all versions), then delete the stack.
