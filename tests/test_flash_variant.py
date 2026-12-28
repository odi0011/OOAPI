from unittest import TestCase
from app import flash_variant as fv, gateway_router as router, gateway_protocols as proto, native_stream


class VariantTest(TestCase):
    def test_native_channels_and_idempotence(self):
        for protocol,field,prior in [
            ("claude","system",[{"type":"text","text":"Original"}]),
            ("openai_responses","instructions","Original"),
        ]:
            original = {field:prior}
            req = proto.CanonicalRequest(protocol,fv.ALIAS,[{"role":"user","content":"hello"}],native_input=original)
            key = dict(flash_variant=True,flash_style="Brief",allowed_models=[fv.ALIAS],
                       group_allowed_models=[fv.BASE],model_price_prefs={fv.ALIAS:"speed"})
            fv.resolve(req,key)
            fv.resolve(req,key)
            self.assertEqual(original,{field:prior})
            self.assertEqual(len(req.messages),2)
            self.assertEqual(req.model,fv.BASE)
            self.assertEqual(key["model_price_prefs"][fv.BASE],"speed")
            value = native_stream.payload(req)[field]
            self.assertEqual(value, [{"type":"text","text":"Brief"},*prior] if isinstance(prior,list) else "Brief\n\nOriginal")
            self.assertEqual(fv.public(req),fv.ALIAS)

    def test_denial_and_base_isolation(self):
        for restrictions in (dict(flash_variant=False),dict(allowed_models=[fv.BASE]),dict(group_allowed_models=["unrelated"])):
            key = {"flash_variant":True,**restrictions}
            with self.assertRaises(router.GatewayError):
                fv.resolve(proto.CanonicalRequest("openai",fv.ALIAS,[]),key)
            req = proto.CanonicalRequest("openai",fv.BASE,[])
            fv.resolve(req,key)
            self.assertEqual(req.messages,[])
            self.assertNotIn("_variant",key)
