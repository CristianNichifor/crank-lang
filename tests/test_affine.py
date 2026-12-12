"""Check the conservative proof procedure against finite concrete domains."""
import itertools
import random
import unittest
from crank_lang.semantics.affine import Affine, proves


class AffineProofTests(unittest.TestCase):
    def test_interval_proofs_are_sound_for_signed_coefficients(self):
        rng = random.Random(20261203)
        for _ in range(500):
            lo_x,lo_y = rng.randrange(5),rng.randrange(5)
            hi_x,hi_y = lo_x+rng.randrange(5),lo_y+rng.randrange(5)
            assumptions = [Affine(-lo_x,(("X",1),)),Affine(hi_x,(("X",-1),)),
                           Affine(-lo_y,(("Y",1),)),Affine(hi_y,(("Y",-1),))]
            a,b,c = rng.randrange(-8,9),rng.randrange(-8,9),rng.randrange(-30,31)
            expression = Affine(c,tuple((n,k) for n,k in [("X",a),("Y",b)] if k))
            if proves(expression,assumptions,{"X","Y"}):
                for x,y in itertools.product(range(lo_x,hi_x+1),range(lo_y,hi_y+1)):
                    self.assertGreaterEqual(a*x+b*y+c,0)

    def test_nonunit_bounds_round_in_the_safe_direction(self):
        for coefficient in range(1,8):
            for constant in range(-20,21):
                lower = Affine(constant,(("X",coefficient),))
                upper = Affine(constant,(("X",-coefficient),))
                for condition in (lower,upper):
                    for threshold in range(12):
                        goal = Affine(-threshold,(("X",1),))
                        if proves(goal,[condition],{"X"}):
                            for x in range(50):
                                actual = condition.constant + condition.terms[0][1]*x
                                if actual >= 0: self.assertGreaterEqual(x,threshold)

    def test_no_relational_elimination_is_assumed(self):
        relation = Affine(0,(("X",1),("Y",-1)))
        self.assertTrue(proves(relation,[relation],{"X","Y"}))
        self.assertFalse(proves(Affine(-1,(("X",1),)),[relation],{"X","Y"}))


if __name__ == "__main__": unittest.main()
