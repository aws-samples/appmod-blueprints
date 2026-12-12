#!/usr/bin/env python3
"""
sweep-cloudfront.py HUB_CLUSTER_NAME
Deletes CloudFront VPC origins and distributions associated with a peeks hub cluster.
Called by task kind-kro-ack:destroy step 6a.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sweep_lib as sl  # noqa: E402

# The disable -> wait for Deployed -> delete sequence is shared with the workshop
# reaper (#1299, #1301) so the two teardown paths cannot drift apart again.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                'workshop', 'scripts'))
from sweep.reapers.cloudfront import disable_and_delete  # noqa: E402

hub = sys.argv[1] if len(sys.argv) > 1 else 'peeks-hub'
try:
    # Same profile as the aws CLI calls of the task, credentials checked up front:
    # without them the listing below "found nothing" and the sweep reported success.
    cf = sl.client('cloudfront')
except sl.CredentialsError as e:
    print(f'ERROR sweep-cloudfront: {e}. Nothing was swept.', file=sys.stderr)
    sl.record_failure('sweep-cloudfront')
    sys.exit(sl.CREDENTIALS_EXIT)

# A failed list call is not an empty account (review #1318). Both listings used to be
# printed and then forgotten: with the two of them throttled the script announced
# "No CloudFront resources to clean up.", exited 0 and recorded nothing, so destroy
# reported complete without ever having looked. Each failure is recorded, and the
# "nothing found" line below says so instead of claiming the account is clean.
listed = True

# Find the VPC origin of this hub. cloudfront-attach-origin.sh names it
# "<hub>-platform-vpc-origin", and it is matched exactly (review #1355): even with the
# separator, startswith(hub + '-') also matched a neighbour hub named "<hub>-2".
VPC_ORIGIN_NAME = f'{hub}-platform-vpc-origin'
vo_ids = set()
try:
    items = cf.list_vpc_origins().get('VpcOriginList', {}).get('Items', [])
    for item in items:
        if item['Name'] == VPC_ORIGIN_NAME:
            vo_ids.add(item['Id'])
            print(f'  Found VPC origin: {item["Id"]} ({item["Name"]})')
except Exception as e:
    print(f'  list-vpc-origins error: {e}', file=sys.stderr)
    listed = False
    sl.record_failure('sweep-cloudfront')

# Find distributions that reference our VPC origin or carry this hub's Comment.
# cloudfront-reserve-domain.sh writes the Comment "<hub>-platform", and it is matched
# exactly (reviews #1318, #1355): startswith(hub) matched "x-hub2-platform", and
# startswith(hub + '-') still matched "x-hub-2-platform", another hub's distribution.
DIST_COMMENT = f'{hub}-platform'
dist_ids = set()
try:
    dists = cf.list_distributions().get('DistributionList', {}).get('Items', [])
    for d in dists:
        comment = d.get('Comment', '')
        if comment == DIST_COMMENT:
            dist_ids.add(d['Id'])
            print(f'  Found distribution by comment: {d["Id"]} ({comment})')
            continue
        for o in d.get('Origins', {}).get('Items', []):
            if o.get('VpcOriginConfig', {}).get('VpcOriginId', '') in vo_ids:
                dist_ids.add(d['Id'])
                print(f'  Found distribution by VPC origin: {d["Id"]}')
                break
except Exception as e:
    print(f'  list-distributions error: {e}', file=sys.stderr)
    listed = False
    sl.record_failure('sweep-cloudfront')

if not vo_ids and not dist_ids:
    if listed:
        print('  No CloudFront resources to clean up.')
    else:
        print('  ERROR sweep-cloudfront: a listing failed, so nothing could be swept and '
              'nothing can be declared clean. Recorded for destroy\'s final check.',
              file=sys.stderr)
    sys.exit(0)

# Disable then delete distributions: waits up to ~20 min for Deployed, also when the
# distribution was already Enabled=False but still InProgress, and retries a
# DistributionNotDisabled refusal. Never raises, and returns False when the distribution
# is still there.
#
# That False has to be recorded (review #1318). Throwing it away made the never-Deployed
# case silent end to end: the distribution survives, its VPC origin then fails with
# CannotDeleteEntityWhileInUse, this script still exits 0, nothing is written to
# private/destroy-sweep-failures, and destroy prints "✓ Destroy complete." over a live
# distribution and a live VPC origin. Like every other sweep, the exit stays 0 and the
# failures file is what destroy's final check reads.
left = []
for dist_id in sorted(dist_ids):
    if not disable_and_delete(cf, dist_id, print):
        left.append(f'distribution {dist_id}')

time.sleep(5)
for vo_id in sorted(vo_ids):
    try:
        etag = cf.get_vpc_origin(Id=vo_id)['ETag']
        cf.delete_vpc_origin(Id=vo_id, IfMatch=etag)
        print(f'  ✓ deleted VPC origin {vo_id}')
    except Exception as e:
        # An origin that disappeared between the listing and this call is gone, which is
        # the outcome we wanted — the same way the helper treats NoSuchDistribution.
        # Counting it as residue (review #1318) failed destroy over a deleted resource.
        if sl.err_code(e) == 'NoSuchVpcOrigin':
            print(f'  ✓ VPC origin {vo_id} already gone')
            continue
        print(f'  VPC origin {vo_id}: {e}', file=sys.stderr)
        left.append(f'VPC origin {vo_id}')

if left:
    print(f'  ERROR sweep-cloudfront: still present after the sweep: {", ".join(left)}. '
          f'Recorded for destroy\'s final check; destroy will NOT report complete.', file=sys.stderr)
    sl.record_failure('sweep-cloudfront')
