#!/bin/bash
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Adds the DMS Tenant Project ID to the Network Attachment's producer accept
# list. Entries are bare project IDs (no "=<limit>" suffix, unlike Service
# Attachment consumer accept lists), and `update --producer-accept-list`
# replaces the whole list, so existing entries are kept explicitly.

export PROJECT_ID="your-project-id"
export REGION="your-region"
export NETWORK_ATTACHMENT="your-network-attachment-name"
export DMS_TENANT_ID="your-dms-tenant-project-id"

EXISTING=$(gcloud compute network-attachments describe "${NETWORK_ATTACHMENT}" \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --format="value(producerAcceptLists.list(separator=','))")

if [[ ",${EXISTING}," != *",${DMS_TENANT_ID},"* ]]; then
  gcloud compute network-attachments update "${NETWORK_ATTACHMENT}" \
    --project="${PROJECT_ID}" \
    --region="${REGION}" \
    --producer-accept-list="${EXISTING:+${EXISTING},}${DMS_TENANT_ID}"
fi
