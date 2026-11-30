# VM の公開の IP アドレス。画面に出さないよう sensitive にする。
# 取り出すときは terraform output -raw prod_public_ip。
output "prod_public_ip" {
  description = "本番の VM の公開の IPv4 アドレス"
  value       = oci_core_instance.prod.public_ip
  sensitive   = true
}
